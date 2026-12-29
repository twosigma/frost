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

SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c decode.c grouped.c build/heads.c
INCLUDE_DIR := ../vec_common
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zfhmin_zvfh_zvl256b
APP_TUNE_FLAGS := -fno-tree-vectorize
UNROLL_LOOPS :=
include ../../common/common.mk

build/heads.c: generate.py
	mkdir -p build
	python3 $< > $@.tmp
	mv $@.tmp $@

clean: clean-heads
.PHONY: clean-heads
clean-heads:
	rm -f build/heads.c build/heads.c.tmp
