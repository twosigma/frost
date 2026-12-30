#    Copyright 2026 John Goodacre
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

# The clocks of the VCU118's RVY designs, from the description build.py uses:
# $(call vcu118_metadata,EXPRESSION) prints a value of its module m.
VCU118_METADATA_DIR := $(dir $(lastword $(MAKEFILE_LIST)))../../fpga/common
vcu118_metadata = $(shell PYTHONPATH="$(VCU118_METADATA_DIR)" \
  python3 -B -c 'import vcu118_metadata as m; print($(1))')

# FROST_PURECAP=1 builds the RVY purecap firmware instead (purecap.mk).
FROST_PURECAP ?= 0
ifeq ($(FROST_PURECAP),1)
include purecap.mk
else

# U-Boot v2026.10, built with the FROST drivers in a private source tree.
UBOOT_REV := 5508406582f6f7120dce0c4b3059819a41788db2
CROSS_COMPILE ?= riscv64-linux-
BUILD_DIR ?= $(CURDIR)/build
SOURCE_DIR := $(BUILD_DIR)/source
OUTPUT_DIR := $(BUILD_DIR)/out
JOBS ?= 8
# The firmware is for the default bitstream of build.py: the RVY hybrid design,
# which runs integer firmware, with the vector unit. RVY_HYBRID=0 is for a
# design without RVY (build.py --no-rvy), VECTOR for the vector unit in either.
RVY_HYBRID ?= 1
ifneq ($(filter-out 0 1,$(RVY_HYBRID))$(words $(RVY_HYBRID)),1)
$(error RVY_HYBRID must be 0 or 1 (got '$(RVY_HYBRID)'))
endif
VECTOR ?= $(RVY_HYBRID)
VLEN ?=

ifeq ($(RVY_HYBRID),1)
# The RVY build has several clocks (build.py --cpu-clock-hz); give another than
# its default as FPGA_CPU_CLK_FREQ. The tree, and the memory below the
# capability tag table in it, come from the board's generator.
ifeq ($(filter 0 1,$(VECTOR)),)
$(error VECTOR must be 0 or 1 (got '$(VECTOR)'))
endif
ifeq ($(VECTOR),1)
VCU118_VLEN := $(or $(strip $(VLEN)),256)
ifneq ($(strip $(filter-out 128 256 512,$(VCU118_VLEN)) $(word 2,$(VCU118_VLEN))),)
$(error VLEN must be 128, 256 or 512 (got '$(VLEN)'))
endif
else ifneq ($(and $(filter command line override,$(origin VLEN)),$(VLEN)),)
$(error VLEN requires VECTOR=1 (got VLEN='$(VLEN)', VECTOR='$(VECTOR)'))
endif
ifeq ($(VECTOR),1)
HYBRID_DEFAULT_CLOCK := $(call vcu118_metadata,m.VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ)
HYBRID_CLOCKS := $(call vcu118_metadata,*m.VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES)
else
HYBRID_DEFAULT_CLOCK := $(call vcu118_metadata,m.VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ)
HYBRID_CLOCKS := $(call vcu118_metadata,*m.VCU118_CPU_CLOCK_HZ_CHOICES)
endif
ifeq ($(strip $(HYBRID_CLOCKS)),)
$(error cannot read the VCU118 clocks from fpga/common/vcu118_metadata.py)
endif
HYBRID_CLOCK := $(or $(strip $(FPGA_CPU_CLK_FREQ)),$(strip $(FROST_CPU_CLK_HZ)),$(HYBRID_DEFAULT_CLOCK))
ifneq ($(filter $(HYBRID_CLOCKS),$(HYBRID_CLOCK)),$(HYBRID_CLOCK))
$(error the RVY hybrid design runs at one of $(HYBRID_CLOCKS) Hz (got '$(HYBRID_CLOCK)'))
endif
VCU118_CLK_ARG := FPGA_CPU_CLK_FREQ=$(HYBRID_CLOCK)
# The boot ROM and FSBL of an RVY design: RV64Y predecode images, and a DDR
# that ends below the capability tag table.
VCU118_RVY_ARG := FROST_RVY=1 FROST_RVY_HYBRID=1
HYBRID_VARIANT := hybrid-linux$(if $(filter 1,$(VECTOR)),-vector)
VCU118_DTS := $(BUILD_DIR)/frost_vcu118_$(HYBRID_VARIANT)_$(HYBRID_CLOCK).dts
ifeq ($(VECTOR),1)
VCU118_DTB := ../../boards/vcu118/frost_hybrid_vector$(if $(filter-out 256,$(VCU118_VLEN)),_v$(VCU118_VLEN)).dtb
else
VCU118_DTB := ../../boards/vcu118/frost_hybrid.dtb
endif
else ifeq ($(VECTOR),1)
VCU118_VECTOR_CLOCK_HZ := $(strip $(file <$(dir $(lastword $(MAKEFILE_LIST)))../../fpga/common/vcu118_vector_cpu_clock_hz.txt))
ifeq ($(VCU118_VECTOR_CLOCK_HZ),)
$(error missing VCU118 vector CPU clock)
endif
VCU118_CLK_ARG := FPGA_CPU_CLK_FREQ=$(VCU118_VECTOR_CLOCK_HZ)
$(if $(filter-out $(VCU118_VECTOR_CLOCK_HZ),$(FPGA_CPU_CLK_FREQ) $(FROST_CPU_CLK_HZ)),$(error VECTOR=1 flash firmware is for the $(VCU118_VECTOR_CLOCK_HZ) Hz build only))
VCU118_VLEN := $(or $(strip $(VLEN)),256)
ifneq ($(strip $(filter-out 128 256 512,$(VCU118_VLEN)) $(word 2,$(VCU118_VLEN))),)
$(error VLEN must be 128, 256 or 512 (got '$(VLEN)'))
endif
VCU118_DTS := ../../boards/vcu118/dts/frost_vcu118_vector.dts
VCU118_DTB := ../../boards/vcu118/frost_vector$(if $(filter-out 256,$(VCU118_VLEN)),_v$(VCU118_VLEN)).dtb
else ifeq ($(VECTOR),0)
ifneq ($(filter command line override,$(origin VLEN)),)
ifneq ($(VLEN),)
$(error VLEN requires VECTOR=1 (got VLEN='$(VLEN)', VECTOR='$(VECTOR)'))
endif
endif
VCU118_CLK_ARG :=
VCU118_DTS := ../../boards/vcu118/dts/frost_vcu118.dts
VCU118_DTB := ../../boards/vcu118/frost.dtb
else
$(error VECTOR must be 0 or 1 (got '$(VECTOR)'))
endif

.PHONY: all clean
all: u-boot.bin

$(SOURCE_DIR)/.frost-source:
	mkdir -p "$(SOURCE_DIR)"
	git -C "$(SOURCE_DIR)" init
	git -C "$(SOURCE_DIR)" fetch --depth 1 https://github.com/u-boot/u-boot.git $(UBOOT_REV)
	git -C "$(SOURCE_DIR)" checkout --detach $(UBOOT_REV)
	touch "$@"

u-boot.bin: $(SOURCE_DIR)/.frost-source frost_net10g_uboot.c frost_spi.c configs/frost_vcu118_defconfig Makefile check_config.py
	cp frost_net10g_uboot.c "$(SOURCE_DIR)/drivers/net/frost_net10g.c"
	cp frost_spi.c "$(SOURCE_DIR)/drivers/spi/frost_spi.c"
	cp configs/frost_vcu118_defconfig "$(SOURCE_DIR)/configs/"
	@if ! grep -q CONFIG_FROST_NET10G "$(SOURCE_DIR)/drivers/net/Makefile"; then \
		printf '\nobj-$$(CONFIG_FROST_NET10G) += frost_net10g.o\n' >> "$(SOURCE_DIR)/drivers/net/Makefile"; \
		printf '\nconfig FROST_NET10G\n\tbool "FROST Ethernet MAC"\n\tdepends on DM_ETH\n' >> "$(SOURCE_DIR)/drivers/net/Kconfig"; \
	fi
	@if ! grep -q CONFIG_FROST_SPI "$(SOURCE_DIR)/drivers/spi/Makefile"; then \
		printf '\nobj-$$(CONFIG_FROST_SPI) += frost_spi.o\n' >> "$(SOURCE_DIR)/drivers/spi/Makefile"; \
		printf '\nconfig FROST_SPI\n\tbool "FROST SPI controller"\n\tdepends on DM_SPI\n' >> "$(SOURCE_DIR)/drivers/spi/Kconfig"; \
	fi
	$(MAKE) -C "$(SOURCE_DIR)" O="$(OUTPUT_DIR)" CROSS_COMPILE="$(CROSS_COMPILE)" frost_vcu118_defconfig
	python3 check_config.py configs/frost_vcu118_defconfig "$(OUTPUT_DIR)/.config"
	$(MAKE) -C "$(SOURCE_DIR)" O="$(OUTPUT_DIR)" CROSS_COMPILE="$(CROSS_COMPILE)" -j$(JOBS)
	cp "$(OUTPUT_DIR)/u-boot.bin" "$@"
	cp "$(OUTPUT_DIR)/u-boot" u-boot.elf

clean:
	rm -rf "$(BUILD_DIR)/out" u-boot.bin u-boot.elf

.PHONY: firmware dtb
firmware: all dtb
	$(MAKE) -C ../apps/bootrom RISCV_PREFIX="$(CROSS_COMPILE)"$(if $(VCU118_CLK_ARG), $(VCU118_CLK_ARG))$(if $(VCU118_RVY_ARG), $(VCU118_RVY_ARG))
	$(MAKE) -C ../apps/fsbl RISCV_PREFIX="$(CROSS_COMPILE)"$(if $(VCU118_CLK_ARG), $(VCU118_CLK_ARG))$(if $(VCU118_RVY_ARG), $(VCU118_RVY_ARG))
	python3 ../../linux/opensbi_build.py --out "$(BUILD_DIR)/opensbi" \
	  --cross "$(CROSS_COMPILE)" --jobs $(JOBS)$(if $(filter 1,$(RVY_HYBRID)), --rvy-hybrid)


ifeq ($(RVY_HYBRID),1)
# The clock is in the source's name only, so the tree is compiled every time.
.PHONY: $(VCU118_DTB)
$(VCU118_DTS): $(wildcard ../../boards/vcu118/dts/*)
	mkdir -p "$(BUILD_DIR)"
	python3 ../../boards/vcu118/dts/gen_device_tree.py --variant $(HYBRID_VARIANT) \
	  --cpu-clock-hz $(HYBRID_CLOCK) -o "$@"
endif

dtb: $(VCU118_DTB)
# The profile and ISA switches can change between invocations.
.PHONY: $(VCU118_DTB)
ifeq ($(VECTOR),1)
# The vector trees are for VLEN 256 and the default vector settings;
# build_vector_dtb.py gives them this build's ISA.
$(VCU118_DTB): $(VCU118_DTS) build_vector_dtb.py
	python3 build_vector_dtb.py "$<" "$@" --vlen $(VCU118_VLEN)$(if $(filter 1,$(RVY_HYBRID)), --rvy-hybrid)
else
$(VCU118_DTB): $(VCU118_DTS)
	dtc -I dts -O dtb -o "$@" "$<"
endif

endif
