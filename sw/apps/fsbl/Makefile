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

# FROST 2nd-Stage Bootloader (FSBL): loaded by Core Boot ROM from SPI NOR flash
# into on-chip SRAM at 0x0000_4000. Verifies DRAM calibration & ECC scrub,
# loads OpenSBI (fw_jump.bin), Device Tree (frost.dtb), and U-Boot Proper
# (u-boot.bin) from SPI NOR flash into DRAM, verifies CRC-32 checksums, and
# enters OpenSBI -> U-Boot Proper in DRAM.
FPGA_CPU_CLK_FREQ ?= 200000000

OPT_LEVEL     := -O2
# The RVY purecap FSBL is built for size, as the boot ROM is: the boot ROM
# reads the FSBL from SPI flash at about 180 cycles a byte, which costs more
# than the slower code saves.
ifeq ($(FROST_PURECAP),1)
OPT_LEVEL     := -Os
endif
UNROLL_LOOPS  :=
LINKER_SCRIPT := link.ld
SRC_C         := ../../lib/src/uart.c fsbl.c
GENERATE_IMEM_INIT := 0
# Fixed low image. Inherited build settings must not move the reset code
# or put the program on top of a fixed DDR test address.
BRAM_ONLY := 1
include ../../common/common.mk
