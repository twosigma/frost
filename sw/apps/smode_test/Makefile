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

# S-mode (supervisor privilege) directed test.
SRC_C := main.c
# clang calls memcpy for a structure assignment; GCC does not here.
ifeq ($(FROST_PURECAP),1)
SRC_C += ../../lib/src/string.c
endif
include ../../common/common.mk
