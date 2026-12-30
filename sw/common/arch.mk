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

# Architecture strings for the rv64/lp64 software build. The core is RV64-only.
#
# App and backend Makefiles compose their -march strings from
# $(FROST_XLEN_PREFIX) plus their own extension suffix, and pick the
# matching ABI and linker emulation from the variables below.

FROST_XLEN_PREFIX  := rv64
FROST_INT_ABI      := lp64
FROST_FP_ABI       := lp64d
FROST_LD_EMULATION := elf64lriscv

# The DDR layout of the design a build is for (the capability tag table of an
# RVY design), shared by common builds, assembler-only builds and suites.
include $(dir $(lastword $(MAKEFILE_LIST)))ddr_layout.mk

# RVY purecap build (FROST_PURECAP=1, see purecap.mk): RV64Y with M, A and the
# compressed subset that RV64Y keeps, capability levels (Zylg), no hybrid mode.
FROST_PURECAP_ARCH := rv64ymac_zicsr_zifencei_zylg
FROST_PURECAP_ABI  := l64pc128
# The same with F and D, for programs that use the floating-point registers
# (FROST_PURECAP_FP=1). RV64Y has no Zcd.
FROST_PURECAP_FP_ARCH := rv64ymafdc_zicsr_zifencei_zylg
FROST_PURECAP_FP_ABI  := l64pc128d
