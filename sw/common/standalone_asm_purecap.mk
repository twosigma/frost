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

# RVY purecap variant of the standalone assembly build, included by
# standalone_asm.mk when FROST_PURECAP=1. The integer GNU build is the default
# and does not read this file.
#
# The source is assembled by the RVY LLVM's clang, still without the C
# preprocessor, with the assembler symbol FROST_PURECAP defined: a source that
# supports this build selects its capability instructions with
# ".ifdef FROST_PURECAP". Such a program starts with PCC as the root capability
# and no other capability: it derives every pointer from PCC (lly, or auipc
# and yaddrw), and its memory image carries no tags.
#
# Point FROST_RVY_LLVM at the compiler's install prefix. The ELF is converted
# by GNU objcopy, as in purecap.mk.

ifeq ($(strip $(FROST_RVY_LLVM)),)
ifneq ($(MAKECMDGOALS),clean)
$(error FROST_PURECAP=1 needs FROST_RVY_LLVM set to the RVY LLVM install prefix)
endif
endif
ifneq ($(MEM_CONFIG),bram)
$(error FROST_PURECAP=1 supports MEM_CONFIG=bram only)
endif

# Any GNU objcopy that reads 64-bit RISC-V ELF files.
FROST_PURECAP_OBJCOPY ?= riscv64-unknown-elf-objcopy

# The program's integer architecture with RV64Y as its base and capability
# levels (Zylg): rv64ia_zicsr becomes rv64ya_zicsr_zylg.
FROST_PURECAP_MARCH ?= $(patsubst $(FROST_XLEN_PREFIX)i%,$(FROST_XLEN_PREFIX)y%,$(ARCH))_zylg
ARCH := $(FROST_PURECAP_MARCH)
ABI  := $(FROST_PURECAP_ABI)

# lld does not relax capability code sequences.
AS      := $(FROST_RVY_LLVM)/bin/clang --target=riscv64-unknown-elf -c -x assembler \
           -mno-relax -Wa,--defsym,FROST_PURECAP=1
LD      := $(FROST_RVY_LLVM)/bin/ld.lld
OBJCOPY := $(FROST_PURECAP_OBJCOPY)
OBJDUMP := $(FROST_RVY_LLVM)/bin/llvm-objdump

LINKER_SCRIPT := $(basename $(LINKER_SCRIPT))_purecap.ld

# The debug build's assembler flags are GNU as spellings.
ifeq ($(FROST_DEBUG),1)
$(error FROST_PURECAP=1 does not support FROST_DEBUG=1 for standalone assembly)
endif
