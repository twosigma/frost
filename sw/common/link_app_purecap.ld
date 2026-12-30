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
 * Linker script for an RVY purecap application loaded into DDR and started
 * from the U-Boot prompt with "go" (FROST_PURECAP=1 FROST_PURECAP_APP=1).
 *
 * The whole program lives in a 16 MiB block of DDR at U-Boot's load address:
 *   [0x84000000, +4 MiB)  the image U-Boot loads (sw.bin): code, read-only
 *                         data, __cap_relocs and the .data load image
 *   [0x84400000, +4 MiB)  .data, .bss and the stack, set up by the startup
 *                         code on every run, so "go" can be repeated
 *   [0x84800000, +8 MiB)  heap
 * Nothing of the program is in low BRAM. The MMIO symbols are the ones every
 * FROST program uses. Sections: link_purecap_sections.ld.
 */

ENTRY(_start)

MEMORY
{
    ROM  (rx)  : ORIGIN = 0x84000000, LENGTH = 4M
    RAM  (rwx) : ORIGIN = 0x84400000, LENGTH = 4M
    DDR  (rwx) : ORIGIN = 0x84800000, LENGTH = 8M
    MMIO (rw)  : ORIGIN = 0x40000000, LENGTH = 44
    PCCPAD (r) : ORIGIN = 0x85000000, LENGTH = 0x3B000000   /* not part of the program */
}

__stack_reserve = 1M;
__stack_align = 4096;

INCLUDE ../../common/link_purecap_sections.ld
