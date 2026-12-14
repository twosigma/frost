/* Linker script for riscv-arch-test on FROST, bram config.
 *
 * Code, data and the signature area all live in the 256 KiB low BRAM (95 KiB
 * ROM, the 1 KiB debug slice, 160 KiB RAM), so neither cached tier is
 * involved: this is the pure ISA-conformance tier. Data and signatures share
 * the 160 KiB RAM. Use a separate run with --mem-config ddr for images that
 * exceed low BRAM. That tier uses link_arch_test.ld. This suite runs only in
 * simulation.
 *
 * The .data load image sits directly after .rodata and crt0 copies it into
 * RAM. A load image that does not fit in the rest of the ROM continues across
 * the debug slice (nothing writes it without a debugger attached) into RAM,
 * where it can overlap its own destination, so crt0 copies backward
 * (memmove-safe for dest > src). Such a copy overwrites its own load image,
 * so the test cannot restart from a CPU reset alone; the bench runs each
 * test once.
 */

ENTRY(_start)

MEMORY
{
    ROM (rx)  : ORIGIN = 0x00000000, LENGTH = 95K
    DEBUG (rx): ORIGIN = 0x00017C00, LENGTH = 1K  /* debug-module slice: reserved, never allocated */
    RAM (rwx) : ORIGIN = 0x00018000, LENGTH = 160K

    MMIO (rw) : ORIGIN = 0x40000000, LENGTH = 40
}

_end_of_stack = ORIGIN(RAM) + LENGTH(RAM);
PROVIDE(_stack_top = _end_of_stack);

SECTIONS
{
    .text : {
        KEEP(*(.init))
        *(.text*)
        *(.text.*)
    } > ROM

    .rodata : {
        *(.rodata*)
        *(.rodata.*)
        *(.srodata*)
        . = ALIGN(4);
    } > ROM

    .data : AT(ADDR(.rodata) + SIZEOF(.rodata)) {
        __data_load_start = LOADADDR(.data);
        __data_start      = .;
        *(.data*)
        . = ALIGN(4);
    } > RAM

    /* Startup copies one span. Mirror any input-alignment gap in ROM. */
    .sdata : AT(LOADADDR(.data) + (ADDR(.sdata) - ADDR(.data))) {
        *(.sdata*)
        . = ALIGN(4);
        __data_end = .;
    } > RAM

    .sbss : {
        __sbss_start = .;
        *(.sbss*)
        *(.scommon*)
        . = ALIGN(4);
        __sbss_end = .;
    } > RAM

    .bss : {
        __bss_start = .;
        *(.bss*)
        *(COMMON)
        . = ALIGN(4);
        __bss_end = .;
    } > RAM

    /* No heap needed for arch tests */

    /DISCARD/ : {
        *(.eh_frame*)
        *(.eh_frame_hdr*)
    }

    /* The bench reads the signature in place (model_test.h, RVMODEL_HALT). */
    frost_bram_signature = begin_signature;

    PROVIDE(__global_pointer$ = ADDR(.sdata) + 0x800);
    PROVIDE(UART_ADDR           = 0x40000000);
    PROVIDE(UART_RX_DATA_ADDR   = 0x40000004);
    PROVIDE(UART_RX_STATUS_ADDR = 0x40000024);
    PROVIDE(FIFO0_ADDR      = 0x40000008);
    PROVIDE(FIFO1_ADDR      = 0x4000000C);
    PROVIDE(MTIME_LO_ADDR    = 0x40000010);
    PROVIDE(MTIME_HI_ADDR    = 0x40000014);
    PROVIDE(MTIMECMP_LO_ADDR = 0x40000018);
    PROVIDE(MTIMECMP_HI_ADDR = 0x4000001C);
    PROVIDE(MSIP_ADDR        = 0x40000020);
}

ASSERT(LOADADDR(.sdata) - __data_load_start == ADDR(.sdata) - __data_start,
       "startup copy requires equal .sdata offsets")
