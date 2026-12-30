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

# RVY purecap firmware (FROST_PURECAP=1), included by the Makefile in place of
# the integer rules. Everything is compiled with the RVY LLVM named by
# FROST_RVY_LLVM, and every product goes to $(BUILD_DIR), build-purecap by
# default, so the integer firmware beside it is not touched:
#
#   make FROST_PURECAP=1 FROST_RVY_LLVM=<prefix>             u-boot.bin, u-boot.elf
#   make FROST_PURECAP=1 FROST_RVY_LLVM=<prefix> firmware    also bootrom.bin, fsbl.bin,
#                                                            fw_jump.bin, frost.dtb
#
# Upstream OpenSBI and U-Boot have no RVY support, so both come from the RVY
# ports at pinned commits, fetched at build time like the integer U-Boot.
# OpenSBI gets patches-purecap-opensbi/ (the CHERI exception causes delegated
# to S-mode, stidc and utidc enabled below M-mode, misaligned vector accesses
# left to S-mode, and from linux/opensbi_frost.patch the cache write-back
# before a reset and the matching of PMU events). Its ISA has no F or D, so it
# does not emulate a misaligned floating-point load or store: S-mode gets the
# trap. U-Boot gets patches-purecap/ (a hart without Zyhybrid, and "go" for
# bare-metal applications) and the two FROST drivers.
#
# FROST_PURECAP_HYBRID=1 builds the same firmware for the Zyhybrid design
# (FROST_RVY_HYBRID=1), in build-purecap-hybrid: OpenSBI and U-Boot are entered
# in integer pointer mode and switch to capability pointer mode themselves, and
# U-Boot starts an integer kernel. That design resets in integer pointer mode
# and its boot ROM and FSBL are the integer ones, so "firmware" leaves them out.
#
# VECTOR=1 with FROST_PURECAP_HYBRID=1 is for that design with the vector unit
# (build.py --rvy --rvy-hybrid --vector): the device tree names V, for the
# integer kernel, at VLEN (128, 256 or 512; 256 by default) and with the vector
# settings of the environment, and the default clock is that design's.
#
# UBOOT_CONFIG_FRAGMENT names an optional file of CONFIG_ lines that replace
# the same symbols of the defconfig, for a simulation image that runs a boot
# command without a console: configs/frost_purecap_go_sim.config starts the
# application hw/sim/native/uboot_boot.py preloads.

ifeq ($(strip $(FROST_RVY_LLVM)),)
ifneq ($(MAKECMDGOALS),clean)
$(error FROST_PURECAP=1 needs FROST_RVY_LLVM set to the RVY LLVM install prefix)
endif
endif

include ../common/arch.mk

# Capabilities Limited u-boot, branch capltd-rvy-2026.10 (U-Boot 2026.04 base).
UBOOT_PURECAP_REPO := https://github.com/Capabilities-Limited/u-boot.git
UBOOT_PURECAP_REV  := 067d43784ced4768825fd5b40e2ea98a11608341
# Capabilities Limited cheri-alliance-opensbi, branch cheri-rvy-0910-toooba-fixes
# (OpenSBI 1.8 base).
OPENSBI_PURECAP_REPO := https://github.com/Capabilities-Limited/cheri-alliance-opensbi.git
OPENSBI_PURECAP_REV  := 03d9696f100369e8aca2eef65b24d137d3e43ab9

FROST_PURECAP_HYBRID ?= 0
ifeq ($(FROST_PURECAP_HYBRID),1)
BUILD_DIR ?= $(CURDIR)/build-purecap-hybrid
OPENSBI_PURECAP_ARCH := $(FROST_PURECAP_ARCH)_zyhybrid
UBOOT_HYBRID_FRAGMENT := configs/frost_purecap_hybrid.config
DTS_VARIANT := hybrid-linux
else ifeq ($(FROST_PURECAP_HYBRID),0)
BUILD_DIR ?= $(CURDIR)/build-purecap
OPENSBI_PURECAP_ARCH := $(FROST_PURECAP_ARCH)
UBOOT_HYBRID_FRAGMENT :=
DTS_VARIANT := purecap
else
$(error FROST_PURECAP_HYBRID must be 0 or 1)
endif
# Only the integer kernel of the hybrid design reads V from the tree.
VECTOR ?= 0
ifeq ($(VECTOR),1)
ifneq ($(FROST_PURECAP_HYBRID),1)
$(error VECTOR=1 with FROST_PURECAP=1 needs FROST_PURECAP_HYBRID=1)
endif
VCU118_VLEN := $(or $(strip $(VLEN)),256)
ifneq ($(strip $(filter-out 128 256 512,$(VCU118_VLEN)) $(word 2,$(VCU118_VLEN))),)
$(error VLEN must be 128, 256 or 512 (got '$(VLEN)'))
endif
DTS_VARIANT := hybrid-linux-vector
else ifneq ($(VECTOR),0)
$(error VECTOR must be 0 or 1 (got '$(VECTOR)'))
endif
# The default clock is build.py's for the design: the vector design's with
# VECTOR=1, else the scalar one's. The purecap-only design has no VECTOR
# setting; build.py gives it the vector unit, and so that clock, unless
# --no-vector.
ifeq ($(origin FPGA_CPU_CLK_FREQ),undefined)
ifeq ($(FROST_PURECAP_HYBRID)$(VECTOR),10)
FPGA_CPU_CLK_FREQ := $(call vcu118_metadata,m.VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ)
else
FPGA_CPU_CLK_FREQ := $(call vcu118_metadata,m.VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ)
endif
endif
ifeq ($(strip $(FPGA_CPU_CLK_FREQ)),)
$(error cannot read the VCU118 clocks from fpga/common/vcu118_metadata.py)
endif
JOBS ?= 8
UBOOT_SOURCE   := $(BUILD_DIR)/u-boot-source
UBOOT_OUTPUT   := $(BUILD_DIR)/u-boot-out
OPENSBI_SOURCE := $(BUILD_DIR)/opensbi-source
OPENSBI_OUTPUT := $(BUILD_DIR)/opensbi-out
UBOOT_PATCHES  := $(sort $(wildcard patches-purecap/*.patch))
OPENSBI_PATCHES := $(sort $(wildcard patches-purecap-opensbi/*.patch))
UBOOT_DEFCONFIG := frost_vcu118_purecap_defconfig
UBOOT_CONFIG_FRAGMENT ?=
UBOOT_FRAGMENTS := $(strip $(UBOOT_HYBRID_FRAGMENT) $(UBOOT_CONFIG_FRAGMENT))

LLVM_BIN := $(FROST_RVY_LLVM)/bin
# The boot ROM and FSBL, built for the purecap-only design and its clock.
PURECAP_APP_ARGS := FROST_PURECAP=1 FROST_RVY_LLVM="$(FROST_RVY_LLVM)" \
  FROST_RVY=1 FPGA_CPU_CLK_FREQ=$(strip $(FPGA_CPU_CLK_FREQ))

# U-Boot's own LLVM build: the compiler driver for C, assembly and
# preprocessing, lld, and the LLVM binary tools.
UBOOT_MAKE = $(MAKE) -C "$(UBOOT_SOURCE)" O="$(UBOOT_OUTPUT)" \
	LD="$(LLVM_BIN)/ld.lld" \
	CC="$(LLVM_BIN)/clang --target=riscv64-unknown-elf -Qunused-arguments" \
	CPP="$(LLVM_BIN)/clang-cpp --target=riscv64-unknown-elf -Qunused-arguments" \
	AR="$(LLVM_BIN)/llvm-ar" NM="$(LLVM_BIN)/llvm-nm" STRIP="$(LLVM_BIN)/llvm-strip" \
	OBJCOPY="$(LLVM_BIN)/llvm-objcopy --allow-broken-links" OBJDUMP="$(LLVM_BIN)/llvm-objdump"

.PHONY: all clean firmware opensbi dtb
all: $(BUILD_DIR)/u-boot.bin

# The fragments u-boot.bin was made with: a change, also dropping one, rebuilds
# it.
UBOOT_CONFIG_STAMP := $(BUILD_DIR)/.frost-uboot-config
.PHONY: FORCE
$(UBOOT_CONFIG_STAMP): FORCE
	@mkdir -p "$(BUILD_DIR)"
	@echo "$(UBOOT_FRAGMENTS)" | cmp -s - "$@" || echo "$(UBOOT_FRAGMENTS)" > "$@"

# A private checkout at the pinned commit with the patches applied. It is
# rebuilt from the pin when a patch changes.
$(UBOOT_SOURCE)/.frost-source: $(UBOOT_PATCHES) purecap.mk
	mkdir -p "$(UBOOT_SOURCE)"
	git -C "$(UBOOT_SOURCE)" init -q
	git -C "$(UBOOT_SOURCE)" fetch --depth 1 $(UBOOT_PURECAP_REPO) $(UBOOT_PURECAP_REV)
	git -C "$(UBOOT_SOURCE)" checkout -q --force --detach $(UBOOT_PURECAP_REV)
	git -C "$(UBOOT_SOURCE)" clean -q -fdx
	for p in $(abspath $(UBOOT_PATCHES)); do git -C "$(UBOOT_SOURCE)" apply "$$p" || exit 1; done
	touch "$@"

# As for U-Boot: the pinned commit with the patches applied, made again from
# the pin when a patch changes.
$(OPENSBI_SOURCE)/.frost-source: $(OPENSBI_PATCHES) purecap.mk
	mkdir -p "$(OPENSBI_SOURCE)"
	git -C "$(OPENSBI_SOURCE)" init -q
	git -C "$(OPENSBI_SOURCE)" fetch --depth 1 $(OPENSBI_PURECAP_REPO) $(OPENSBI_PURECAP_REV)
	git -C "$(OPENSBI_SOURCE)" checkout -q --force --detach $(OPENSBI_PURECAP_REV)
	git -C "$(OPENSBI_SOURCE)" clean -q -fdx
	for p in $(abspath $(OPENSBI_PATCHES)); do git -C "$(OPENSBI_SOURCE)" apply "$$p" || exit 1; done
	touch "$@"

$(BUILD_DIR)/u-boot.bin: $(UBOOT_SOURCE)/.frost-source frost_net10g_uboot.c frost_spi.c \
		configs/$(UBOOT_DEFCONFIG) $(UBOOT_FRAGMENTS) $(UBOOT_CONFIG_STAMP) \
		Makefile purecap.mk check_config.py
	cp frost_net10g_uboot.c "$(UBOOT_SOURCE)/drivers/net/frost_net10g.c"
	cp frost_spi.c "$(UBOOT_SOURCE)/drivers/spi/frost_spi.c"
	@if ! grep -q CONFIG_FROST_NET10G "$(UBOOT_SOURCE)/drivers/net/Makefile"; then \
		printf '\nobj-$$(CONFIG_FROST_NET10G) += frost_net10g.o\n' >> "$(UBOOT_SOURCE)/drivers/net/Makefile"; \
		printf '\nconfig FROST_NET10G\n\tbool "FROST Ethernet MAC"\n\tdepends on DM_ETH\n' >> "$(UBOOT_SOURCE)/drivers/net/Kconfig"; \
	fi
	@if ! grep -q CONFIG_FROST_SPI "$(UBOOT_SOURCE)/drivers/spi/Makefile"; then \
		printf '\nobj-$$(CONFIG_FROST_SPI) += frost_spi.o\n' >> "$(UBOOT_SOURCE)/drivers/spi/Makefile"; \
		printf '\nconfig FROST_SPI\n\tbool "FROST SPI controller"\n\tdepends on DM_SPI\n' >> "$(UBOOT_SOURCE)/drivers/spi/Kconfig"; \
	fi
	@# The defconfig, with the fragments' symbols replacing its own.
	@if [ -n "$(UBOOT_FRAGMENTS)" ]; then \
		symbols=$$(sed -n 's/^\(# \)\{0,1\}\(CONFIG_[A-Za-z0-9_]*\).*/\2/p' $(UBOOT_FRAGMENTS) | paste -sd'|'); \
		grep -v -E "^(# )?($$symbols)[= ]" configs/$(UBOOT_DEFCONFIG) > "$(BUILD_DIR)/frost_defconfig"; \
		cat $(UBOOT_FRAGMENTS) >> "$(BUILD_DIR)/frost_defconfig"; \
	else \
		cp configs/$(UBOOT_DEFCONFIG) "$(BUILD_DIR)/frost_defconfig"; \
	fi
	cp "$(BUILD_DIR)/frost_defconfig" "$(UBOOT_SOURCE)/configs/$(UBOOT_DEFCONFIG)"
	$(UBOOT_MAKE) $(UBOOT_DEFCONFIG)
	python3 check_config.py "$(BUILD_DIR)/frost_defconfig" "$(UBOOT_OUTPUT)/.config"
	$(UBOOT_MAKE) -j$(JOBS)
ifneq ($(FROST_PURECAP_HYBRID),1)
	@# The hart has capability pointer mode only: no mode switch may be left.
	@if "$(LLVM_BIN)/llvm-objdump" -d "$(UBOOT_OUTPUT)/u-boot" | grep -E '\sy(modesw[yi]|moder|modew)\s'; then \
		echo "u-boot contains a Zyhybrid instruction" >&2; exit 1; \
	fi
endif
	cp "$(UBOOT_OUTPUT)/u-boot" "$(BUILD_DIR)/u-boot.elf"
	cp "$(UBOOT_OUTPUT)/u-boot.bin" "$@"

# fw_jump from the builder of the integer firmware, linux/opensbi_build.py,
# with the same layout (firmware at 0x80000000, U-Boot at +2 MiB, a1 passed
# through); it is given the port's source, the RVY LLVM and the purecap ISA.
# The port does not take linux/opensbi_frost.patch: its sbi_trap_ldst.c differs
# from the integer firmware's, and the patch does not apply to it. Its patches
# carry over the parts the port needs.
opensbi: $(BUILD_DIR)/fw_jump.bin
$(BUILD_DIR)/fw_jump.bin: $(OPENSBI_SOURCE)/.frost-source ../../linux/opensbi_frost_defconfig \
		../../linux/opensbi_build.py purecap.mk
	python3 ../../linux/opensbi_build.py --out "$(OPENSBI_OUTPUT)" --jobs $(JOBS) \
	  --source "$(OPENSBI_SOURCE)" --llvm "$(FROST_RVY_LLVM)" \
	  --isa $(OPENSBI_PURECAP_ARCH) --abi $(FROST_PURECAP_ABI) --no-frost-patch
	cp "$(OPENSBI_OUTPUT)/platform/generic/firmware/fw_jump.elf" "$(BUILD_DIR)/fw_jump.elf"
	cp "$(OPENSBI_OUTPUT)/platform/generic/firmware/fw_jump.bin" "$@"

# The tree names the CPU clock (timebase, UART, NIC and SPI clocks). The
# committed purecap tree is for the board's rated clock, which an RVY bitstream
# does not take by default; for every other clock, the default one included,
# gen_device_tree.py writes it. FPGA_CPU_CLK_FREQ=<Hz> on this make names the
# clock of a bitstream built with build.py --cpu-clock-hz. The boot ROM and FSBL
# take the same clock. A stamp holding the variant and the clock rebuilds the
# tree when one changes.
VCU118_RATED_CLOCK := $(call vcu118_metadata,m.VCU118_SCALAR_CLOCK_FREQ)
DTB_CLOCK_STAMP := $(BUILD_DIR)/.frost-dtb-clock
ifneq ($(MAKECMDGOALS),clean)
$(shell mkdir -p "$(BUILD_DIR)" && { echo "$(DTS_VARIANT) $(strip $(FPGA_CPU_CLK_FREQ))" | \
  cmp -s - "$(DTB_CLOCK_STAMP)" || \
  echo "$(DTS_VARIANT) $(strip $(FPGA_CPU_CLK_FREQ))" > "$(DTB_CLOCK_STAMP)"; })
endif

dtb: $(BUILD_DIR)/frost.dtb
ifeq ($(DTS_VARIANT) $(strip $(FPGA_CPU_CLK_FREQ)),purecap $(VCU118_RATED_CLOCK))
$(BUILD_DIR)/frost.dtb: ../../boards/vcu118/dts/frost_vcu118_purecap.dts ../../boards/vcu118/dts/frost_vcu118.dts $(DTB_CLOCK_STAMP)
	mkdir -p "$(BUILD_DIR)"
	dtc -I dts -O dtb -o "$@" "$<"
else
$(BUILD_DIR)/frost.dtb: ../../boards/vcu118/dts/gen_device_tree.py ../../boards/vcu118/dts/frost_vcu118.dts \
		../../boards/vcu118/dts/frost_vcu118_vector.dts $(DTB_CLOCK_STAMP)
	mkdir -p "$(BUILD_DIR)"
	python3 ../../boards/vcu118/dts/gen_device_tree.py --variant $(DTS_VARIANT) \
	  --cpu-clock-hz $(strip $(FPGA_CPU_CLK_FREQ)) -o "$(BUILD_DIR)/frost_vcu118_clocked.dts"
ifeq ($(VECTOR),1)
	python3 build_vector_dtb.py "$(BUILD_DIR)/frost_vcu118_clocked.dts" "$@" \
	  --vlen $(VCU118_VLEN) --rvy-hybrid
else
	dtc -I dts -O dtb -o "$@" "$(BUILD_DIR)/frost_vcu118_clocked.dts"
endif
endif
ifeq ($(VECTOR),1)
# The vector settings can change between invocations.
.PHONY: $(BUILD_DIR)/frost.dtb
endif

firmware: all opensbi dtb
ifneq ($(FROST_PURECAP_HYBRID),1)
	$(MAKE) -C ../apps/bootrom $(PURECAP_APP_ARGS)
	cp ../apps/bootrom/sw.bin "$(BUILD_DIR)/bootrom.bin"
	$(MAKE) -C ../apps/fsbl $(PURECAP_APP_ARGS)
	cp ../apps/fsbl/sw.bin "$(BUILD_DIR)/fsbl.bin"
endif

# The fetched sources stay; only what was built goes.
clean:
	$(RM) -r "$(UBOOT_OUTPUT)" "$(OPENSBI_OUTPUT)"
	$(RM) "$(BUILD_DIR)/u-boot.bin" "$(BUILD_DIR)/u-boot.elf" "$(BUILD_DIR)/fw_jump.bin" \
	  "$(BUILD_DIR)/fw_jump.elf" "$(BUILD_DIR)/frost.dtb" "$(BUILD_DIR)/frost_defconfig" \
	  "$(UBOOT_CONFIG_STAMP)" \
	  "$(BUILD_DIR)/bootrom.bin" "$(BUILD_DIR)/fsbl.bin" "$(DTB_CLOCK_STAMP)" \
	  "$(BUILD_DIR)/frost_vcu118_clocked.dts"
