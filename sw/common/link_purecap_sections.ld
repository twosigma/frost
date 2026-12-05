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
 * Sections, symbols and fit checks shared by the RVY purecap linker scripts
 * (FROST_PURECAP=1). The including script defines MEMORY (ROM, RAM, DDR,
 * PCCPAD), __stack_reserve and __stack_align. See link_purecap.ld.
 */

_end_of_stack = ORIGIN(RAM) + LENGTH(RAM);
PROVIDE(_stack_top = _end_of_stack);
__freertos_irq_stack_top = _end_of_stack;

SECTIONS
{
    .text : {
        KEEP(*(.init))
        *(.text*)
        *(.text.*)
        . = ALIGN(4);
    } > ROM

    .rodata : {
        *(EXCLUDE_FILE(*data3_big*) .rodata*)
        *(.srodata*)
        . = ALIGN(16);
    } > ROM

    .cache_profile_text : {
        *(.cache_profile_text*)
        . = ALIGN(4);
    } > ROM

    .cache_profile_rodata : {
        *(.cache_profile_rodata*)
        . = ALIGN(8);
    } > ROM

    __cap_relocs : {
        __start___cap_relocs = .;
        KEEP(*(__cap_relocs))
        __stop___cap_relocs = .;
    } > ROM

    /* Written once at start-up, read-only afterwards: lld makes every
     * capability to an object here read-only (the relro sections). Its own
     * output section, so that .data is not relro. crt0 copies both sections
     * with one loop, from __data_load_start to __data_end. */
    .data.rel.ro : ALIGN(16) {
        __data_start = .;
        *(.data.rel.ro*)
        *(.got .got.*)
        . = ALIGN(16);
    } > RAM AT > ROM
    __data_load_start = LOADADDR(.data.rel.ro);

    .data : ALIGN(16) {
        *(.data*)
        *(.sdata*)
        . = ALIGN(16);
        __data_end = .;
    } > RAM AT > ROM

    .sbss (NOLOAD) : ALIGN(16) {
        __sbss_start = .;
        *(.sbss*)
        *(.scommon*)
        . = ALIGN(16);
        __sbss_end = .;
    } > RAM

    .bss (NOLOAD) : ALIGN(16) {
        __bss_start = .;
        *(.bss*)
        *(COMMON)
        . = ALIGN(16);
        __bss_end = .;
    } > RAM

    __stack_base = ALIGN(__bss_end, __stack_align);

    .ddr_text : {
        __ddr_text_start = .;
        *(.ddr_text*)
        . = ALIGN(4);
        __ddr_text_end = .;
    } > DDR

    .ddr_rodata : ALIGN(16) {
        __ddr_rodata_start = .;
        *data3_big*(.rodata*)
        *(.ddr_rodata*)
        . = ALIGN(16);
        __ddr_rodata_end = .;
    } > DDR

    .ddr_data : ALIGN(16) {
        __ddr_data_start = .;
        *(.ddr_data*)
        . = ALIGN(16);
        __ddr_data_end = .;
    } > DDR

    .ddr_bss (NOLOAD) : ALIGN(16) {
        __ddr_bss_start = .;
        *(.ddr_bss*)
        . = ALIGN(16);
        __ddr_bss_end = .;
    } > DDR

    .ddr_heap (NOLOAD) : {
        . = ALIGN(16);
        _heap_start = .;
    } > DDR
    _heap_end = ORIGIN(DDR) + LENGTH(DDR);

    .pad.cheri.pcc (NOLOAD) : { *(.pad.cheri.pcc) } > PCCPAD

    /DISCARD/ : {
        *(.eh_frame*)
        *(.eh_frame_hdr*)
    }

    PROVIDE(UART_ADDR           = 0x40000000);
    PROVIDE(UART_RX_DATA_ADDR   = 0x40000004);
    PROVIDE(UART_RX_STATUS_ADDR = 0x40000024);
    PROVIDE(UART_TX_STATUS_ADDR = 0x40000028);
    PROVIDE(FIFO0_ADDR      = 0x40000008);
    PROVIDE(FIFO1_ADDR      = 0x4000000C);
    PROVIDE(MTIME_LO_ADDR    = 0x40000010);
    PROVIDE(MTIME_HI_ADDR    = 0x40000014);
    PROVIDE(MTIMECMP_LO_ADDR = 0x40000018);
    PROVIDE(MTIMECMP_HI_ADDR = 0x4000001C);
    PROVIDE(MSIP_ADDR        = 0x40000020);
    PROVIDE(DMA_ENGINE_ADDR  = 0x40020000);
    PROVIDE(MEMORY_ERROR_ADDR = 0x40021000);
    PROVIDE(NIC_ADDR         = 0x40030000);
}

ASSERT(LOADADDR(.data) + SIZEOF(.data) <= ORIGIN(ROM) + LENGTH(ROM),
       "ROM overflow: the loaded program image does not fit")

ASSERT(LOADADDR(.data) - LOADADDR(.data.rel.ro) == ADDR(.data) - ADDR(.data.rel.ro),
       "the .data.rel.ro and .data load images are not spaced as in RAM: one copy loop would misplace .data")

ASSERT(__stack_base <= _end_of_stack - __stack_reserve,
       "RAM overflow: data+bss eats into the stack reserve")
