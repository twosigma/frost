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

# Both DDR companions write the signature at the same BRAM address.
SRC_C := ../../lib/src/uart.c
ifeq ($(FROST_RVA23_COUNTER_TRAPS),1)
ifneq ($(MAKECMDGOALS),clean)
ifeq ($(FROST_PRIV_STATE),1)
$(error Select one DDR privilege companion because both use the same BRAM signature address)
endif
ifneq ($(MEM_CONFIG),ddr)
$(error FROST_RVA23_COUNTER_TRAPS requires MEM_CONFIG=ddr)
endif
endif
SRC_C += counter_traps.c
EXTRA_ASM_SRC := probes.S ../itlb_test/pages.S
else
SRC_C += main.c
# Optional DDR companion runs before the unchanged profile program.
ifeq ($(FROST_PRIV_STATE),1)
MEM_CONFIG ?= ddr
ifneq ($(MEM_CONFIG),ddr)
$(error FROST_PRIV_STATE requires MEM_CONFIG=ddr)
endif
SRC_C += priv_state.c
EXTRA_LDFLAGS += -Wl,--wrap=main
endif
endif

include ../../common/common.mk
