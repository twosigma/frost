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

# Bare metal uses the common DDR loader. Linux links exactly the same kernels.
SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c
EXTRA_ASM_SRC := kernels.S
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zihpm_zifencei_zba_zbb_zbs_zicond_zfhmin_zvfh_zvfhmin_zvbb_zvbc_zvkt_zvkg_zvkned_zvknhb_zvl256b
OPT_LEVEL := -O2
UNROLL_LOOPS :=
APP_TUNE_FLAGS := -fno-tree-vectorize -fno-tree-loop-distribute-patterns
ifneq ($(FROST_VEC_UTIL_PAGE),)
ifeq ($(filter bare 4k 2m,$(FROST_VEC_UTIL_PAGE)),)
$(error FROST_VEC_UTIL_PAGE must be bare, 4k or 2m)
endif
PAGE_bare := 0
PAGE_4k := 12
PAGE_2m := 21
APP_TUNE_FLAGS += -DMATRIX_SMODE=$(PAGE_$(FROST_VEC_UTIL_PAGE))
endif
FROST_VECTOR_FP_LANES ?= 4
FROST_VEC_MUL_LANES ?= 8
override EXTRA_CFLAGS += -DVEC_FP_LANES=$(FROST_VECTOR_FP_LANES) -DVEC_MUL_LANES=$(FROST_VEC_MUL_LANES)
MEM_CONFIG ?= ddr
include ../../common/common.mk

$(EXECUTABLE_ELF_FILE): matrix.def matrix_common.h pmu_baremetal.h

LINUX_FLAGS := -march=rv64$(FROST_MARCH_EXTENSIONS) -mabi=lp64d -O2 -Wall -Wextra -Werror \
               -fno-tree-vectorize -DMATRIX_LINUX -DVEC_FP_LANES=$(FROST_VECTOR_FP_LANES) -DVEC_MUL_LANES=$(FROST_VEC_MUL_LANES)
LINUX_ELFS := vec_util_matrix_linux_static vec_util_matrix_linux_dyn vec_util_matrix_empty
.PHONY: linux clean-linux
linux: $(LINUX_ELFS)
vec_util_matrix_linux_static: LINUX_FLAGS += -static
vec_util_matrix_linux_static vec_util_matrix_linux_dyn: main.c kernels.S matrix.def matrix_common.h pmu_linux.h
	$(CC) $(LINUX_FLAGS) main.c kernels.S -o $@
vec_util_matrix_empty: empty.c
	$(CC) $(LINUX_FLAGS) $< -o $@
clean: clean-linux
clean-linux:
	$(RM) $(LINUX_ELFS)
