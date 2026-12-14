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

# Exhaustive legality check over all 8,192 unit-stride-class (mop = 00) vector
# load and store encodings, all 256 whole-register alignments under vill = 1,
# and state preservation for every reserved class. VEC_VLEN fixes the expected
# width for guarded data transfers. Raw encodings need no vector extension.
# Leave room beside the instruction tables in the 95 KiB BRAM image.
OPT_LEVEL ?= -Os
UNROLL_LOOPS ?=
SRC_C := ../../lib/src/uart.c main.c
EXTRA_ASM_SRC := sweep_tables.S
include ../../common/common.mk
