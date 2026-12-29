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
OPT_LEVEL := -O2
UNROLL_LOOPS :=
APP_TUNE_FLAGS := -fno-tree-vectorize -fno-tree-loop-distribute-patterns
ifneq ($(strip $(FROST_MATRIX_TEST_SEED)),)
APP_TUNE_FLAGS += -DMATRIX_TEST_SEED=$(FROST_MATRIX_TEST_SEED)ULL
endif
include ../../common/common.mk
