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

# Sv39 fetch-translation directed test.
SRC_C := main.c
# Page-aligned code pages that the S/U-mode cases execute through non-identity
# mappings. They are placed statically, so the test needs no runtime code copies
# and also runs in the fetch-fuzz build (itlb_test_fetch_fuzz).
EXTRA_ASM_SRC := pages.S
# L1I_TEST_BYTES is the target's L1I capacity. It sizes the run of nops that
# evicts a line from the L1I. Use 16384 for the default, 32768 for VCU118 and
# 65536 for X3.
L1I_TEST_BYTES ?= 16384
override EXTRA_CFLAGS += -DL1I_TEST_BYTES=$(L1I_TEST_BYTES)
include ../../common/common.mk
