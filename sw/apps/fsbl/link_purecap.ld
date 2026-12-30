/*
 *    Copyright (c) 2026 John Goodacre.
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

/**
 * Linker script for the RVY purecap build of the 2nd-Stage Bootloader (FROST_PURECAP=1).
 * Same memory map as link.ld beside it; the sections are the shared purecap
 * ones (common/link_purecap.ld explains what differs from the integer build).
 */

ENTRY(_start)

MEMORY
{
    ROM  (rx)  : ORIGIN = 0x00004000, LENGTH = 79K
    DEBUG (rx) : ORIGIN = 0x00017C00, LENGTH = 1K
    RAM  (rwx) : ORIGIN = 0x00018000, LENGTH = 160K
    DDR  (rwx) : ORIGIN = 0x80000000, LENGTH = DEFINED(__frost_ddr_usable_bytes) ? __frost_ddr_usable_bytes : 1024M
    MMIO (rw)  : ORIGIN = 0x40000000, LENGTH = 44
    PCCPAD (r) : ORIGIN = 0x00040000, LENGTH = 0x3FFC0000   /* no memory here */
}

__stack_reserve = 64K;
__stack_align = 4096;

INCLUDE ../../common/link_purecap_sections.ld
