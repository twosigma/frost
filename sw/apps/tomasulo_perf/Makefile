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

# IPC measurement across dependent and independent instruction chains, which
# shows how much latency the out-of-order core hides.
# Its RVY purecap build needs F and D (Benches 8 to 13).
FROST_PURECAP_FP := 1
SRC_C   := ../../lib/src/uart.c tomasulo_perf.c ../../lib/src/tomasulo_profile_cache.c
# The RVY compiler lowers Bench 14's array initialiser to a memcpy call.
ifeq ($(FROST_PURECAP),1)
SRC_C   += ../../lib/src/string.c
endif
include ../../common/common.mk
