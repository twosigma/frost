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

# Makefile for the cached-region (DDR) tier test application
# Writes/reads distinct patterns across the high-address cached region
# (CACHED_BASE = 0x8000_0000) to exercise cache hits, misses, fills and dirty
# writebacks through the L1/L2 hierarchy and the per-tier memory path.
# Code/data/stack stay in the low BRAM, and the test reaches the cached region
# through absolute-address volatile pointers and a .ddr_rodata array, so the
# default linker script is enough.
SRC_C   := ../../lib/src/uart.c ddr_test.c
# Fixed low image. Inherited build settings must not move the reset code
# or put the program on top of a fixed DDR test address.
BRAM_ONLY := 1
include ../../common/common.mk
