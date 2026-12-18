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

# Directed timer interrupt checks for device stores and on-chip LR/SC.
SRC_C := ../../lib/src/uart.c main.c
EXTRA_ASM_SRC := probes.S
EXTRA_LDFLAGS += -Wl,-T,scratch.ld
include ../../common/common.mk

sw.elf: scratch.ld
