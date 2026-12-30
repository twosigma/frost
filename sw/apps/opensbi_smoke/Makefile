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

# OpenSBI fw_jump boots an S-mode payload using the FROST boot layout.
# linux/opensbi_build.py builds the firmware from linux/opensbi; link.ld
# keeps the payload in its first mapped DDR leaf. MEM_CONFIG is ignored.
#
# The helper checks firmware inputs on every make and discards build/opensbi
# when the configuration, source, build options or toolchain changes.
# clean keeps matching firmware; distclean removes the cache.

FROST_ROOT := $(abspath $(CURDIR)/../../..)
BOARD_DIR  := $(FROST_ROOT)/linux/buildroot-external/board/frost
RISCV_PREFIX ?= riscv64-linux-
FROST_LINUX_BOARD ?= x3
FROST_LINUX_VECTOR ?= 0
FROST_LINUX_MEM_SIZE ?= 67108864
OPENSBI_SMOKE_PAYLOAD_SRC ?= main.c
OPENSBI_SMOKE_PACKER ?= $(BOARD_DIR)/frost_boot_image.py

CC      := $(RISCV_PREFIX)gcc
OBJCOPY := $(RISCV_PREFIX)objcopy
OBJDUMP := $(RISCV_PREFIX)objdump

OPENSBI_OUT := $(CURDIR)/build/opensbi
FW_BIN      := $(OPENSBI_OUT)/platform/generic/firmware/fw_jump.bin

CFLAGS := -march=rv64imafdc_zicsr_zicntr_zihpm_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause \
          -mabi=lp64d -mcmodel=medany -O2 -Wall -Wextra -I../../lib/include \
          -nostdlib -nostartfiles -static -fno-pie -no-pie -fno-stack-protector -ffreestanding -fno-builtin \
          -fno-unwind-tables -fno-asynchronous-unwind-tables -fno-strict-aliasing $(EXTRA_CFLAGS)

ifeq ($(FROST_LINUX_VECTOR),1)
CFLAGS += -DFROST_SMOKE_VLEN=$(or $(FROST_LINUX_VLEN),256)
endif

.PHONY: all clean distclean FORCE_OPENSBI FORCE_CONFIG

all: sw.mem sw64.mem sw.txt sw_ddr.mem sw_ddr.txt payload.S

FORCE_OPENSBI:

FORCE_CONFIG:

# Records the board, ISA (including FROST_VECTOR_DOT4), boot-shim flags, memory,
# clock, payload, packer and effective C flags. Make writes the settings
# verbatim without passing them through the shell. Replace the stamp only
# when the settings change so repeated builds reuse the payload and images.
ENV_STATE    = $(if $(filter undefined,$(origin $(1))),unset,set:$($(1)))
MATRIX_PROFILE := $(foreach k,STATE TILE INT BF16,$(k)=$(call ENV_STATE,FROST_VECTOR_ZVVM_$(k))) discovery=$(call ENV_STATE,FROST_LINUX_ZVVM)
BF16_PROFILE := zfbfmin=$(call ENV_STATE,FROST_ZFBFMIN) zvfbfmin=$(call ENV_STATE,FROST_VECTOR_ZVFBFMIN) zvfbfwma=$(call ENV_STATE,FROST_VECTOR_ZVFBFWMA) bf16_rolling=$(call ENV_STATE,FROST_VECTOR_BF16_ROLLING) zvfh=$(call ENV_STATE,FROST_VECTOR_ZVFH)
CONFIG_STAMP := .config.stamp
CONFIG_TEXT  := board=$(FROST_LINUX_BOARD) vector=$(FROST_LINUX_VECTOR) vlen=$(FROST_LINUX_VLEN) dot4=$(call ENV_STATE,FROST_VECTOR_DOT4) shim_march=$(call ENV_STATE,FROST_SHIM_MARCH) shim_mabi=$(call ENV_STATE,FROST_SHIM_MABI) memory=$(FROST_LINUX_MEM_SIZE) rvy_hybrid=$(FROST_LINUX_RVY_HYBRID) clock=$(FPGA_CPU_CLK_FREQ) payload=$(OPENSBI_SMOKE_PAYLOAD_SRC) packer=$(OPENSBI_SMOKE_PACKER) $(BF16_PROFILE) $(MATRIX_PROFILE) cflags=$(CFLAGS)

$(CONFIG_STAMP): FORCE_CONFIG
	$(file >$@.tmp,$(CONFIG_TEXT))
	@if cmp -s $@.tmp $@; then rm -f $@.tmp; else mv -f $@.tmp $@; fi

$(FW_BIN): FORCE_OPENSBI
	python3 $(FROST_ROOT)/linux/opensbi_build.py --out $(OPENSBI_OUT) \
	    $(if $(filter 1,$(FROST_LINUX_RVY_HYBRID)),--rvy-hybrid)

payload.elf: $(wildcard $(FROST_ROOT)/fpga/common/zvvm.py $(FROST_ROOT)/sw/apps/vec_common/vec_vtype.h) start.S $(OPENSBI_SMOKE_PAYLOAD_SRC) link.ld ../../lib/include/aplic.h $(CONFIG_STAMP)
	@matrix=$$(python3 $(FROST_ROOT)/fpga/common/zvvm.py --state $(FROST_LINUX_VECTOR) $(or $(FROST_LINUX_VLEN),256)) && \
	$(CC) $(CFLAGS) -DFROST_SMOKE_ZVVM=$$matrix -T link.ld -Wl,--gc-sections -o $@ start.S $(OPENSBI_SMOKE_PAYLOAD_SRC)

payload.bin: payload.elf
	$(OBJCOPY) -O binary $< $@

payload.S: payload.elf
	$(OBJDUMP) -d $< > $@

# One packer run writes every image. Group the outputs so parallel make cannot
# launch competing packers that overwrite the shared DTS/DTB and shim files.
sw.mem sw.txt sw_ddr.mem sw_ddr.txt &: payload.bin $(FW_BIN) $(OPENSBI_SMOKE_PACKER) \
    $(BOARD_DIR)/frost_boot_image.py $(wildcard $(FROST_ROOT)/fpga/common/vcu118_metadata.py \
        $(FROST_ROOT)/fpga/common/vcu118_vector_cpu_clock_hz.txt) \
    $(wildcard $(FROST_ROOT)/fpga/common/bf16.py $(FROST_ROOT)/fpga/common/zvvm.py) $(CONFIG_STAMP)
	python3 $(OPENSBI_SMOKE_PACKER) \
	    --board $(FROST_LINUX_BOARD) --mem-size $(FROST_LINUX_MEM_SIZE) \
	    $(if $(filter 1,$(FROST_LINUX_VECTOR)),--vector,--no-vector) \
	    $(if $(FROST_LINUX_VLEN),--vlen $(FROST_LINUX_VLEN)) \
	    $(if $(filter 1,$(FROST_LINUX_RVY_HYBRID)),--rvy-hybrid) \
	    $(if $(strip $(FPGA_CPU_CLK_FREQ)),--clk "$(FPGA_CPU_CLK_FREQ)") \
	    --firmware $(FW_BIN) --payload payload.bin --out . --cross $(RISCV_PREFIX) \
	    --bootargs "" --model "FROST OpenSBI smoke"

sw64.mem: sw.mem ../../common/make_dword_mem.py
	python3 ../../common/make_dword_mem.py '$<' '$@'

clean:
	rm -f payload.elf payload.bin payload.S sw.mem sw64.mem sw.txt sw_ddr.mem sw_ddr.txt \
	      frost.dts frost.dtb frost_boot_shim.S shim.elf shim.bin $(CONFIG_STAMP) $(CONFIG_STAMP).tmp

distclean: clean
	rm -rf build
