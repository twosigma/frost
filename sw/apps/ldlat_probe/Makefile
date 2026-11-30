#    Copyright (c) 2026 John Goodacre.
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

# Load-to-use latency probe: dependent-load chains with translation off and
# under Sv39, over 1 to 16 DTLB-resident pages, and a dependent-add chain.
SRC_C := ../../lib/src/uart.c main.c
EXTRA_ASM_SRC := loops.S
include ../../common/common.mk
