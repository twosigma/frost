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

SRC_C := ../../lib/src/uart.c main.c
FROST_MARCH_EXTENSIONS := imafdc_zicsr_zicntr_zifencei
EXTRA_ASM_SRC := probes.S ../rva23_u_exec/trap.S dispatch.S
FROST_RVA23_SLICE ?= 0
ifneq ($(words $(FROST_RVA23_SLICE)),1)
$(error select one FROST_RVA23_SLICE value, 0 to 3)
endif
ifeq ($(filter 0 1 2 3,$(FROST_RVA23_SLICE)),)
$(error FROST_RVA23_SLICE must be 0, 1, 2 or 3)
endif
EXTRA_CFLAGS += -DRVA23_SLICE=$(FROST_RVA23_SLICE)
EXTRA_CFLAGS += -DRVA23_SUCCESSOR=5 -DRVA23_STACK=0x40004000 -DRVA23_RESUME_S
include ../../common/common.mk
