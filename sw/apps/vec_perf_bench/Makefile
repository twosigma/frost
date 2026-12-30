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

# Engine probes and paired application kernels; see README.md.
# One vector-length-agnostic executable is used at all three widths.
SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c bench.c workloads.c crypto_bench.c string_wrappers.c fp_shapes.c
EXTRA_ASM_SRC := kernels.S ../vec_string/string_rvv.S ../vec_dot_int/dot_rvv.S \
                 ../vec_dot_fp/dot_fp_rvv.S ../vec_crypto/crypto_rvv.S fp_shapes.S
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zba_zbb_zbs_zicond_zfhmin_zvfh_zvfhmin_zvbb_zvbc_zvkt_zvkg_zvkned_zvknhb_zvl128b
OPT_LEVEL := -O2
UNROLL_LOOPS :=
APP_TUNE_FLAGS := -fno-tree-vectorize -fno-tree-loop-distribute-patterns -ffp-contract=off -fno-math-errno
ifeq ($(MEM_CONFIG),ddr)
LINKER_SCRIPT := link_ddr.ld
override EXTRA_CFLAGS += -DVPERF_STABLE_LAYOUT
endif
override EXTRA_CFLAGS += -DVSTR_STABLE_LAYOUT
override EXTRA_LDFLAGS += -Wl,-u,compare_v_layout,-u,strlen_v_layout,-u,strchr_v_layout,-u,strcpy_v_layout,-u,gemm_v_layout,-u,softmax_v_layout,-u,saxpy_v_layout
override EXTRA_LDFLAGS += -Wl,-u,sum_v_layout,-u,max_v_layout,-u,set_v_layout,-u,stride_v_layout,-u,mac_i16_v_layout
override EXTRA_LDFLAGS += extra_workloads.o -Wl,--wrap=bench_crypto
override EXTRA_LDFLAGS += -Wl,-u,daxpy_v_layout,-u,layernorm_v_layout,-u,copy_m1_v_layout,-u,copy_m8_v_layout,-u,popcount_v_layout
include ../../common/common.mk
$(EXECUTABLE_ELF_FILE): extra_workloads.o
extra_workloads.o: extra_workloads.c Makefile ../../common/common.mk $(BUILD_CONFIG_FILE)
	$(CC) $(CFLAGS) $(APP_TUNE_FLAGS) $(FROST_DEBUG_FLAGS) -MMD -MP -MF .extra_workloads.d -c $< -o $@
ifeq ($(MEM_CONFIG),ddr)
	$(OBJCOPY) --prefix-alloc-sections .vperf_extra $@
endif
clean: clean-extra
.PHONY: clean-extra
clean-extra:
	$(RM) extra_workloads.o .extra_workloads.d
-include .extra_workloads.d
ifeq ($(MEM_CONFIG),ddr)
DDR_SPLIT_SECTIONS += .text.vstr_early .text.vperf_extra .text.vdot_acc2
$(EXECUTABLE_ELF_FILE): ../../common/link_ddr.ld
endif
