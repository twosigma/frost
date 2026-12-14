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

# Machine-timer interrupts swept across a crypto instruction at the ROB head
# and in the vector engine, including SHA-512 beat gaps, swept younger ECALLs,
# and exceptions released from an older WFI.
# The slot 6 contention sweep uses its own handler and instruction stream.
SRC_C := ../../lib/src/uart.c $(if $(filter -DCRYPTO_IRQ_GRANT=%,$(EXTRA_CFLAGS)),grant.c,main.c)
include ../../common/common.mk
