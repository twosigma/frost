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
 * Linker script for the RVY purecap build of a low-BRAM program
 * (FROST_PURECAP=1, MEM_CONFIG=bram). Same memory map, MMIO symbols and fit
 * checks as link.ld; read that file for the hardware coupling. The sections
 * are in link_purecap_sections.ld, shared with the boot ROM and FSBL scripts.
 * What differs from the integer scripts:
 *
 *   __cap_relocs      one record per capability the program must create at
 *                     start-up (ROM; read by frost_purecap_init)
 *   .data.rel.ro      .data.rel.ro and the capability table (.got), before
 *                     .data: both are written at start-up, so they live in
 *                     RAM; they are the relro sections, and lld makes every
 *                     capability to an object in them read-only, so they are
 *                     kept out of .data, whose objects stay writable
 *   16-byte alignment of everything that can hold a capability
 *   __stack_base      the stack capability is bounded to
 *                     [__stack_base, _stack_top); both are aligned to
 *                     __stack_align so the bounds are exact
 *   .pad.cheri.pcc    padding lld adds so that a PCC bounded to the program
 *                     would be representable; nothing uses it, and it is kept
 *                     out of the image
 */

ENTRY(_start)

MEMORY
{
    ROM  (rx)  : ORIGIN = 0x00000000, LENGTH = 95K
    DEBUG (rx) : ORIGIN = 0x00017C00, LENGTH = 1K
    RAM  (rwx) : ORIGIN = 0x00018000, LENGTH = 160K
    DDR  (rwx) : ORIGIN = 0x80000000, LENGTH = DEFINED(__frost_ddr_usable_bytes) ? __frost_ddr_usable_bytes : 1024M
    MMIO (rw)  : ORIGIN = 0x40000000, LENGTH = 44
    PCCPAD (r) : ORIGIN = 0x00040000, LENGTH = 0x3FFC0000   /* no memory here */
}

/* Reserve 112 KiB for the CoreMark-PRO parser stack in the RAM fit check. */
__stack_reserve = 112K;
__stack_align = 4096;

INCLUDE ../../common/link_purecap_sections.ld
