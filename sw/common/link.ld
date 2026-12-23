/* Unified linker script for FROST RISC-V bare-metal programs (hardware and simulation)
 *
 * Memory model shared by hardware and simulation (the cache hierarchy is opaque):
 *   [0x00000000, 0x00040000)  256KiB Normal, JTAG-loadable low BRAM
 *       Instruction and data accesses use the CPU's variable-latency AXI
 *       master. Fetch reaches only the first 128KiB (ROM, DEBUG, and the
 *       start of RAM); above that it raises an instruction access fault.
 *       The CPU performs fetch predecode after the AXI response.
 *       FROST enables instruction/L0 read caching with write-through stores;
 *       the standalone CPU's default leaves this Normal region uncached.
 *       ROM  95KiB: .text + small .rodata (+ .data/.sdata load image)
 *       DEBUG 1KiB @0x17C00: the debug module's execution slice (park loop,
 *           abstract-command and program-buffer words); reserved in every
 *           linker script that uses low BRAM, never allocated, written only
 *           by the DM
 *       RAM 160KiB: .data/.sdata/.sbss/.bss + stack (top at 0x40000)
 *   [0x40000000, 0x40031000)  MMIO: native UART/FIFO/timer/MSIP regs in the
 *       first 44B (named below), the ns16550 UART alias at +0x1000, the
 *       SiFive CLINT alias at +0x10000..+0x1BFFC, the DMA test engine at
 *       +0x20000, and the 4KiB NIC window at +0x30000
 *   [0x80000000, +usable DDR) cached region, DDR-backed, loadable
 *       .ddr_text:             code fetched through the L1I (opt-in)
 *       .ddr_rodata/.ddr_data: large loaded sections (e.g. radix2 FFT tables)
 *       .ddr_bss:              large zero-init sections (zeroed by crt0)
 *       .ddr_heap:             everything else, to the configured usable end
 *
 * Hardware coupling:
 *   - 256KiB low region must match MEM_SIZE_BYTES (hw/rtl/frost.sv) and
 *     bram_words in fpga/load_software/file_to_bram.tcl (65536 words), half of
 *     the axi_bram_ctrl MEM_DEPTH in fpga/build/build_step.tcl.
 *   - ROM must end below 0x20000, the code region the instruction copy holds
 *     (riscv_pkg::LowBramCodeAddrBits).
 *   - The DEBUG slice must match riscv_pkg::DebugSliceBase/DebugSliceBytes;
 *     every other linker script under sw/ that uses low BRAM reserves the
 *     same region.
 *   - 0x80000000 must match CACHED_BASE (hw/rtl/frost.sv / the data-mem
 *     request router).
 *   - MMIO addresses must match the soc_top.sv MmioAddr constants and
 *     the other copies listed in hw/rtl/README.md, "Memory Map".
 *
 * Image emission (two files; loader/sim write the regions separately):
 *   sw.mem      = objcopy -O verilog -R '.ddr_*' ...        (low BRAM image)
 *   sw_ddr.mem  = objcopy -O verilog -j .ddr_text -j .ddr_rodata -j .ddr_data
 *                   --change-addresses -0x80000000 ...      (DDR image, region-relative)
 *
 * Stack: lives in low BRAM for every program. The ASSERT at
 * the bottom keeps any program's data+bss out of the 112KiB __stack_reserve.
 *
 * .ddr_data caveat: it loads in place at its runtime address (LMA == VMA), so
 * unlike low .data, crt0 does not re-initialize it after a reset. The
 * simulation harness reruns BRAM-tier programs after a reset without
 * reloading memory, so .ddr_data may still hold writes from the first run.
 */

ENTRY(_start)

MEMORY
{
    ROM  (rx)  : ORIGIN = 0x00000000, LENGTH = 95K    /* code + read-only data */
    DEBUG (rx) : ORIGIN = 0x00017C00, LENGTH = 1K    /* debug-module slice: reserved, never allocated (hw/rtl/README.md) */
    RAM  (rwx) : ORIGIN = 0x00018000, LENGTH = 160K   /* data + bss + stack */
    DDR  (rwx) : ORIGIN = 0x80000000, LENGTH = DEFINED(__frost_ddr_usable_bytes) ? __frost_ddr_usable_bytes : 1024M
    MMIO (rw)  : ORIGIN = 0x40000000, LENGTH = 44     /* peripherals: UART, FIFOs, timer, MSIP */
}

/* Stack grows downward from the top of low RAM (0x00040000).
 * sp is initialized to this address in crt0.S */
_end_of_stack = ORIGIN(RAM) + LENGTH(RAM);
PROVIDE(_stack_top = _end_of_stack);

/* Reserve 112 KiB for the CoreMark-PRO parser stack in the RAM fit check. */
__stack_reserve = 112K;

/* FreeRTOS ISR stack top - reuses main's stack after scheduler starts */
__freertos_irq_stack_top = _end_of_stack;

SECTIONS
{
    /* ================================================================
     * ROM SECTIONS (read-only, executed in place)
     * ================================================================ */

    .text : {
        KEEP(*(.init))      /* Startup code (crt0.S) - must be first */
        *(.text*)
        *(.text.*)
    } > ROM

    /* Small/hot read-only data stays in low BRAM. Large datasets destined
     * for the cached region are EXCLUDEd here and collected in .ddr_rodata
     * below: add one EXCLUDE_FILE glob per big-data object. Objects can also
     * opt in with __attribute__((section(".ddr_rodata"))). */
    .rodata : {
        *(EXCLUDE_FILE(*data3_big*) .rodata*)   /* radix2-big-64k FFT tables -> DDR */
        *(.srodata*)        /* Small read-only data */
        . = ALIGN(4);
    } > ROM

    /* ================================================================
     * RAM SECTIONS (read-write, copied from ROM by crt0.S)
     * ================================================================ */

    .data : AT(ADDR(.rodata) + SIZEOF(.rodata)) {
        __data_load_start = LOADADDR(.data);   /* Source address in ROM */
        __data_start      = .;                 /* Destination address in RAM */
        *(.data*)
        /* Static PIC library objects still use a GOT. Copy it with .data. */
        *(.got .got.*)
        . = ALIGN(4);
    } > RAM

    /* Startup copies one span. Mirror any input-alignment gap in ROM. */
    .sdata : AT(LOADADDR(.data) + (ADDR(.sdata) - ADDR(.data))) {
        *(.sdata*)
        . = ALIGN(4);
        __data_end = .;     /* End of data to copy from ROM */
    } > RAM

    /*
     * Keep the optional cache report after the data load image to preserve
     * the measured program's code and data addresses.
     */
    .cache_profile_text LOADADDR(.sdata) + SIZEOF(.sdata) : {
        *(.cache_profile_text*)
        . = ALIGN(4);
    } > ROM

    .cache_profile_rodata : {
        *(.cache_profile_rodata*)
        . = ALIGN(4);
    } > ROM

    /* ================================================================
     * BSS SECTIONS (zero-initialized by crt0.S)
     * ================================================================ */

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

    /* ================================================================
     * DDR SECTIONS (cached region; loaded directly by JTAG/sim, not crt0)
     * ================================================================ */

    /* Code executed from the cached region through the L1I (opt-in via
     * __attribute__((section(".ddr_text")))). This is the first DDR section:
     * the dense sw_ddr.txt loader image starts at the lowest .ddr_* LMA, which
     * must stay at ORIGIN(DDR), and an empty .ddr_text leaves .ddr_rodata
     * there. Boot, vectors, and hot code stay in low-BRAM .text. */
    .ddr_text : {
        __ddr_text_start = .;
        *(.ddr_text*)
        . = ALIGN(4);
        __ddr_text_end = .;
    } > DDR

    /* Large read-only datasets (LMA == VMA; written by the loader). */
    .ddr_rodata : {
        __ddr_rodata_start = .;
        *data3_big*(.rodata*)   /* radix2-big-64k 64K-point FFT reference data */
        *(.ddr_rodata*)         /* explicit opt-in via section attribute */
        . = ALIGN(4);
        __ddr_rodata_end = .;
    } > DDR

    /* Large initialized read-write data (LMA == VMA; see caveat in header). */
    .ddr_data : {
        __ddr_data_start = .;
        *(.ddr_data*)
        . = ALIGN(4);
        __ddr_data_end = .;
    } > DDR

    /* Large zero-initialized data; zeroed by crt0. */
    .ddr_bss (NOLOAD) : {
        __ddr_bss_start = .;
        *(.ddr_bss*)
        . = ALIGN(4);
        __ddr_bss_end = .;
    } > DDR

    /* Heap: the rest of configured usable DDR. memory.c's _sbrk allocates
     * [_heap_start, _heap_end); no fixed size carved out here. */
    .ddr_heap (NOLOAD) : {
        . = ALIGN(16);
        _heap_start = .;
    } > DDR
    _heap_end = ORIGIN(DDR) + LENGTH(DDR);

    /* ================================================================
     * DISCARDED SECTIONS
     * ================================================================ */

    /DISCARD/ : {
        *(.eh_frame*)
        *(.eh_frame_hdr*)
    }

    /* ================================================================
     * GLOBAL SYMBOLS
     * ================================================================ */

    /* gp-relative offsets range from -2048 to 2047, covering the first 4 KiB
     * of .sdata/.sbss. */
    PROVIDE(__global_pointer$ = ADDR(.sdata) + 0x800);

    /* Memory-mapped I/O peripheral addresses. These must match the hardware
     * addresses in soc_top.sv. */
    PROVIDE(UART_ADDR           = 0x40000000);  /* UART transmit register (write-only) */
    PROVIDE(UART_RX_DATA_ADDR   = 0x40000004);  /* UART receive data (read consumes byte) */
    PROVIDE(UART_RX_STATUS_ADDR = 0x40000024);  /* UART RX status (bit 0 = data available) */
    PROVIDE(UART_TX_STATUS_ADDR = 0x40000028);  /* UART TX status (bit 0 = TX ready) */
    PROVIDE(FIFO0_ADDR      = 0x40000008);  /* MMIO FIFO 0 */
    PROVIDE(FIFO1_ADDR      = 0x4000000C);  /* MMIO FIFO 1 */
    /* CLINT-compatible timer registers (for RTOS support) */
    PROVIDE(MTIME_LO_ADDR    = 0x40000010);  /* mtime[31:0] - Machine timer low */
    PROVIDE(MTIME_HI_ADDR    = 0x40000014);  /* mtime[63:32] - Machine timer high */
    PROVIDE(MTIMECMP_LO_ADDR = 0x40000018);  /* mtimecmp[31:0] - Timer compare low */
    PROVIDE(MTIMECMP_HI_ADDR = 0x4000001C);  /* mtimecmp[63:32] - Timer compare high */
    PROVIDE(MSIP_ADDR        = 0x40000020);  /* Machine software interrupt pending */
    PROVIDE(DMA_ENGINE_ADDR  = 0x40020000);  /* DMA test engine register window */
    PROVIDE(MEMORY_ERROR_ADDR = 0x40021000); /* memory error unit register window */
    PROVIDE(NIC_ADDR         = 0x40030000);  /* NIC register window */
}

/* ====================================================================
 * FIT CHECKS
 * ==================================================================== */

/* ROM load image (text + rodata + data/sdata copy source + post-timing
 * cache-profile support) must fit ROM.
 * .data/.sdata use AT(expr), which ld does not check against the region. */
ASSERT(ADDR(.cache_profile_rodata) + SIZEOF(.cache_profile_rodata) <=
           ORIGIN(ROM) + LENGTH(ROM),
       "ROM overflow: loaded program image exceeds 95K")

/* RAM data+bss must leave the full stack reserve free below _stack_top. */
ASSERT(__bss_end <= _end_of_stack - __stack_reserve,
       "RAM overflow: data+bss eats into the 112K stack reserve")

ASSERT(LOADADDR(.sdata) - __data_load_start == ADDR(.sdata) - __data_start,
       "startup copy requires equal .sdata offsets")

ASSERT(LOADADDR(.sdata) + SIZEOF(.sdata) <= ORIGIN(ROM) + LENGTH(ROM),
       "ROM overflow: initialized data load image exceeds 95 KiB")
