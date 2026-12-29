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

SRC_C := ../../lib/src/uart.c ../../lib/src/string.c main.c wide.c build/fixtures.c
EXTRA_ASM_SRC := rows.S fold.S ../vec_dot_macs/panels.S ../vec_dot4_q4_bench/q4_kernels.S
INCLUDE_DIR := ../vec_common ../vec_dot4_q4_bench ../vec_dot_macs
FROST_MARCH_EXTENSIONS := imafdcv_zicsr_zicntr_zifencei_zfhmin_zvfh_zvl256b
UNROLL_LOOPS :=

include ../../common/common.mk

build/fixtures.c: generate.py ../vec_dot_macs/fixtures.py
	mkdir -p build
	PYTHONPATH=../vec_dot_macs python3 $< > $@.tmp
	mv $@.tmp $@

clean: clean-fixtures
.PHONY: clean-fixtures
clean-fixtures:
	rm -f build/fixtures.c build/fixtures.c.tmp
