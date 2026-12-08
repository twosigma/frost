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

# Additional FP software methods share the paired benchmark's scalar sources.
SRC_C := ../../lib/src/uart.c ../../lib/src/string.c ../vec_perf_bench/shapes_main.c \
         ../vec_perf_bench/bench.c ../vec_perf_bench/workloads.c ../vec_perf_bench/fp_shapes.c
EXTRA_ASM_SRC := ../vec_perf_bench/kernels.S ../vec_string/string_rvv.S ../vec_dot_int/dot_rvv.S \
                 ../vec_dot_fp/dot_fp_rvv.S ../vec_perf_bench/fp_shapes.S
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zba_zbb_zbs_zicond_zfhmin_zvfh_zvfhmin_zvbb_zvbc_zvkt_zvkg_zvkned_zvknhb_zvksed_zvksh_zvl128b
OPT_LEVEL := -O2
UNROLL_LOOPS :=
APP_TUNE_FLAGS := -DVEC_PERF_FP_SHAPES -fno-tree-vectorize -fno-tree-loop-distribute-patterns -ffp-contract=off -fno-math-errno
include ../../common/common.mk
