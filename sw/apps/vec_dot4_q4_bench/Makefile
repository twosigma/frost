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

# Packed 4-bit matrix-vector kernels, checked against a scalar reference
# and timed on two matrices in cached DDR. Build for VLEN 256 or 512.
SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c
EXTRA_ASM_SRC := q4_kernels.S ../vec_dot_macs/panels.S
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zfhmin_zvfh_zvl256b
# The reference stays scalar.
APP_TUNE_FLAGS := -fno-tree-vectorize

# The loader supplies VEC_VLEN in EXTRA_CFLAGS.
ifneq ($(filter -DVEC_VLEN=%,$(EXTRA_CFLAGS)),)
LOADER_VLEN := $(patsubst -DVEC_VLEN=%,%,$(filter -DVEC_VLEN=%,$(EXTRA_CFLAGS)))
VLEN ?= $(LOADER_VLEN)
ifneq ($(VLEN),$(LOADER_VLEN))
$(error VLEN and VEC_VLEN disagree)
endif
else
VLEN ?= 256
override EXTRA_CFLAGS += -DVEC_VLEN=$(VLEN)
endif
ifneq ($(VLEN),256)
ifneq ($(VLEN),512)
$(error VLEN must be 256 or 512)
endif
endif

# Kernel to time. auto times each at startup and uses the fastest.
# both reports all kernels for this width.
FROST_Q4_KERNEL ?= auto
# Compare the whole value: make's word functions would ignore blanks around a
# name, which main.c would then not recognize.
ifeq ($(FROST_Q4_KERNEL),auto)
else ifeq ($(FROST_Q4_KERNEL),dot4_32)
else ifeq ($(FROST_Q4_KERNEL),dot4_split)
else ifeq ($(FROST_Q4_KERNEL),mv4_512)
else ifeq ($(FROST_Q4_KERNEL),both)
else
$(error FROST_Q4_KERNEL must be auto, dot4_32, dot4_split, mv4_512 or both (got '$(FROST_Q4_KERNEL)'))
endif
override EXTRA_CFLAGS += '-DFROST_Q4_KERNEL="$(FROST_Q4_KERNEL)"'

include ../../common/common.mk
