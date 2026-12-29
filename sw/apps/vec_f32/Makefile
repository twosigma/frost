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

# One binary per vector-length floor, usable at that width or wider.
VLEN ?= 128
SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c
EXTRA_ASM_SRC := ../../lib/src/rvv_f32.S
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zba_zbb_zbs_zicond_zvl$(VLEN)b
APP_TUNE_FLAGS := -fno-tree-vectorize -ffp-contract=off -fno-tree-loop-distribute-patterns
OPT_LEVEL := -O3
UNROLL_LOOPS :=
include ../../common/common.mk
