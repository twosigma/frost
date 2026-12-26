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

# Packed 4-bit matrix-vector benchmark with two kernels at VLEN 256 and one
# at VLEN 512. The benchmark checks scalar results and times two matrices in DDR.
SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c
EXTRA_ASM_SRC := q4_kernels.S ../vec_dot_macs/panels.S
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zfhmin_zvfh_zvl256b
# The reference stays scalar.
APP_TUNE_FLAGS := -fno-tree-vectorize

# Kernel to time. auto times both at startup and uses the faster one. both
# reports the two side by side.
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
