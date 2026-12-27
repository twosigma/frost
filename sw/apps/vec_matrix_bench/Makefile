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

SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c build/panels.c
EXTRA_ASM_SRC := kernels.S
ifeq ($(FROST_MATRIX_COMPARE),rvv)
EXTRA_ASM_SRC += rvv.S
else ifneq ($(FROST_MATRIX_COMPARE),)
$(error FROST_MATRIX_COMPARE accepts rvv or the empty default)
endif
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zfhmin_zvfh_zvl128b
OPT_LEVEL := -O2
UNROLL_LOOPS :=
APP_TUNE_FLAGS := -fno-tree-vectorize -fno-tree-loop-distribute-patterns
MEM_CONFIG ?= ddr
VEC_VLEN ?= 256
override EXTRA_CFLAGS += -DVEC_VLEN=$(VEC_VLEN)
include ../../common/common.mk

build/panels.c: panels.py FORCE
	@mkdir -p build
	@python3 panels.py $(VEC_VLEN) > $@.tmp && \
	    { cmp -s $@.tmp $@ && rm $@.tmp || mv $@.tmp $@; }
