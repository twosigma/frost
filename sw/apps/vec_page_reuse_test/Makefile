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

# Directed test: translated strided, indexed and segment vector loads and
# stores whose element runs reuse earlier page translations, with timing of
# warm same-page forms and VLEN 256 Sv39 address edges in S mode.
SRC_C := ../../lib/src/uart.c main.c
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei
# Keep the scalar checking loops scalar.
APP_TUNE_FLAGS := -fno-tree-vectorize
include ../../common/common.mk
