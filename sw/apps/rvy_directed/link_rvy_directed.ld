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
 * Linker script for the RVY directed programs: FROST's low-BRAM layout
 * (ROM at 0, RAM at 0x18000) with the program's code and constants in ROM
 * and only zero-initialised data in RAM, so no start-up copy is needed.
 * DDR is used through fixed addresses (rvy_test.h).
 */

ENTRY(_start)

MEMORY
{
    ROM  (rx)  : ORIGIN = 0x00000000, LENGTH = 95K
    RAM  (rwx) : ORIGIN = 0x00018000, LENGTH = 160K
    PCCPAD (r) : ORIGIN = 0x00040000, LENGTH = 0x3FFC0000   /* no memory here */
}

_stack_top = ORIGIN(RAM) + LENGTH(RAM);

SECTIONS
{
    .text : {
        KEEP(*(.init))
        *(.text*)
        . = ALIGN(16);
        *(.rodata*)
        . = ALIGN(16);
    } > ROM

    .bss (NOLOAD) : ALIGN(16) {
        *(.tohost)
        *(.bss*)
        . = ALIGN(16);
    } > RAM

    .pad.cheri.pcc (NOLOAD) : { *(.pad.cheri.pcc) } > PCCPAD

    /DISCARD/ : { *(.eh_frame*) *(.riscv.attributes) *(.comment) }
}

ASSERT(SIZEOF(.bss) <= 64K, "RAM overflow")
