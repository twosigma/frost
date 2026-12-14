/* Unified DDR-tier linker script for FROST RISC-V bare-metal programs.
 *
 * The ddr counterpart to link.ld, selected by common.mk and the per-app
 * Makefiles when MEM_CONFIG=ddr. A boot stub (crt0_ddr_boot.S, .boot) runs
 * from the low BRAM ROM and far-jumps to the DDR-resident _start. The whole
 * program, code and data and bss, lives in the cached DDR region at
 * 0x8000_0000, fetched through the L1I and accessed through the L1D. The
 * opt-in .ddr_* sections stay in DDR after the relocated program, and the heap
 * follows. The stack stays in Normal low BRAM, with L0 read caching and
 * write-through AXI stores in the FROST platform, except in a program built
 * with the vector extension, where common.mk defines __frost_ddr_stack_bytes
 * so stack vector accesses use cached DDR throughput and hardware misaligned
 * support between the program and the heap.
 *
 * DDR sections load in place (LMA == VMA): the sim preloads the behavioral DDR
 * from sw_ddr.mem, so crt0's .data copy loop self-copies (a no-op).
 *
 * Image emission (MEM_CONFIG=ddr):
 *   sw.mem     = objcopy -R <whole program + .ddr_*>   (the ROM boot stub only)
 *   sw_ddr.mem = objcopy -j <whole program + .ddr_*> --change-addresses -0x80000000
 */

ENTRY(_start)

MEMORY
{
    ROM  (rx)  : ORIGIN = 0x00000000, LENGTH = 95K    /* boot stub only */
    DEBUG (rx) : ORIGIN = 0x00017C00, LENGTH = 1K    /* debug-module slice: reserved, never allocated (hw/rtl/README.md) */
    RAM  (rwx) : ORIGIN = 0x00018000, LENGTH = 160K   /* stack (top at 0x40000) */
    DDR  (rwx) : ORIGIN = 0x80000000, LENGTH = DEFINED(__frost_ddr_usable_bytes) ? __frost_ddr_usable_bytes : 1024M
    MMIO (rw)  : ORIGIN = 0x40000000, LENGTH = 44     /* peripherals */
}

/* The stack: Normal low BRAM, or for a program built with the vector
 * extension the __frost_ddr_stack_bytes of cached DDR below the heap. */
_end_of_stack = DEFINED(__frost_ddr_stack_bytes) ? _heap_start : ORIGIN(RAM) + LENGTH(RAM);
PROVIDE(_stack_top = _end_of_stack);
__freertos_irq_stack_top = _end_of_stack;

SECTIONS
{
    /* ================================================================
     * ROM: the boot stub only (far-jump to the DDR-resident _start)
     * ================================================================ */
    .boot : {
        KEEP(*(.boot))
    } > ROM

    /* ================================================================
     * DDR: the whole program (code + data + bss), loaded in place
     * ================================================================ */
    .text : {
        KEEP(*(.init))      /* crt0.S _start (apps with a C runtime) */
        *(.text*)
        *(.text.*)
    } > DDR

    .rodata : {
        *(EXCLUDE_FILE(*data3_big*) .rodata*)   /* radix2 FFT tables -> .ddr_rodata */
        *(.srodata*)
        . = ALIGN(4);
    } > DDR

    /* LMA == VMA: crt0's ROM->RAM copy loop self-copies (a no-op). */
    .data : {
        __data_load_start = .;
        __data_start      = .;
        *(.data*)
        /* Include static PIC library pointers in the emitted DDR data image. */
        *(.got .got.*)
        . = ALIGN(4);
    } > DDR

    .sdata : {
        *(.sdata*)
        . = ALIGN(4);
        __data_end = .;
    } > DDR

    .sbss : {
        __sbss_start = .;
        *(.sbss*)
        *(.scommon*)
        . = ALIGN(4);
        __sbss_end = .;
    } > DDR

    .bss : {
        __bss_start = .;
        *(.bss*)
        *(COMMON)
        . = ALIGN(4);
        __bss_end = .;
    } > DDR

    /* ================================================================
     * Opt-in cached-region sections, after the relocated program
     * ================================================================ */
    .ddr_text : {
        __ddr_text_start = .;
        *(.ddr_text*)
        . = ALIGN(4);
        __ddr_text_end = .;
    } > DDR

    .ddr_rodata : {
        __ddr_rodata_start = .;
        *data3_big*(.rodata*)   /* radix2-big-64k FFT reference data */
        *(.ddr_rodata*)
        . = ALIGN(4);
        __ddr_rodata_end = .;
    } > DDR

    .ddr_data : {
        __ddr_data_start = .;
        *(.ddr_data*)
        . = ALIGN(4);
        __ddr_data_end = .;
    } > DDR

    .ddr_bss (NOLOAD) : {
        __ddr_bss_start = .;
        *(.ddr_bss*)
        . = ALIGN(4);
        __ddr_bss_end = .;
    } > DDR

    /*
     * Place the optional cache report after .ddr_bss to preserve program
     * addresses and the bounds crt0 reads. common.mk emits these sections
     * only in the DDR image.
     */
    .cache_profile_text : {
        *(.cache_profile_text*)
        . = ALIGN(4);
    } > DDR

    .cache_profile_rodata : {
        *(.cache_profile_rodata*)
        . = ALIGN(4);
    } > DDR

    /* Heap: the rest of the region (memory.c _sbrk allocates from here),
     * after the stack of a program built with the vector extension. */
    .ddr_heap (NOLOAD) : {
        . = ALIGN(16);
        /* vec_perf_bench places code at the bottom of the reservation.
         * Check the size before adding it, without advancing past that code. */
        __stack_base = .;
        _heap_start = . + (DEFINED(__frost_ddr_stack_bytes) ? __frost_ddr_stack_bytes : 0);
    } > DDR
    _heap_end = ORIGIN(DDR) + LENGTH(DDR);

    /DISCARD/ : {
        *(.eh_frame*)
        *(.eh_frame_hdr*)
    }

    /* ================================================================
     * GLOBAL SYMBOLS
     * ================================================================ */
    PROVIDE(__global_pointer$ = ADDR(.sdata) + 0x800);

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
    PROVIDE(DMA_ENGINE_ADDR  = 0x40020000);  /* DMA test engine register window */
    PROVIDE(MEMORY_ERROR_ADDR = 0x40021000); /* memory error unit register window */
    PROVIDE(NIC_ADDR         = 0x40030000);  /* NIC register window */
}

/* crt0_ddr_boot.S jumps to the constant 0x8000_0000 because RV64 PCREL cannot
 * reach DDR from ROM. Keep _start at that address. */
ASSERT(_start == ORIGIN(DDR), "link_ddr.ld: _start must sit at ORIGIN(DDR) (the rv64 boot stub jumps to the constant 0x80000000)")

ASSERT(DEFINED(__frost_ddr_stack_bytes) ?
       (__frost_ddr_stack_bytes > 0 && __frost_ddr_stack_bytes % 16 == 0 &&
        __frost_ddr_stack_bytes <= _heap_end - __stack_base) : 1,
       "DDR stack must be positive, 16-byte aligned and fit below the heap")
