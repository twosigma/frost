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
 * Linker script for the RVY purecap build of the Core Boot ROM (FROST_PURECAP=1).
 * Same memory map as link.ld beside it; the sections are the shared purecap
 * ones (common/link_purecap.ld explains what differs from the integer build).
 * A stack this small has exact bounds at any 16-byte alignment.
 */

ENTRY(_start)

MEMORY
{
    ROM  (rx)  : ORIGIN = 0x00000000, LENGTH = 12K
    RAM  (rwx) : ORIGIN = 0x00003000, LENGTH = 4K
    DDR  (rwx) : ORIGIN = 0x80000000, LENGTH = DEFINED(__frost_ddr_usable_bytes) ? __frost_ddr_usable_bytes : 1024M
    MMIO (rw)  : ORIGIN = 0x40000000, LENGTH = 44
    PCCPAD (r) : ORIGIN = 0x00040000, LENGTH = 0x3FFC0000   /* no memory here */
}

__stack_reserve = 2K;
__stack_align = 16;

INCLUDE ../../common/link_purecap_sections.ld
