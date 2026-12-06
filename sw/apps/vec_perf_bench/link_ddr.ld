/* Append string code after the original DDR program and data. The common
 * script reserves the stack above .ddr_heap without advancing its location
 * counter; the new section uses the bottom of that reservation. Original
 * data addresses, the stack top, and heap bounds remain unchanged. */
INCLUDE ../../common/link_ddr.ld

EXTERN(compare_v_layout strlen_v_layout strchr_v_layout strcpy_v_layout gemm_v_layout softmax_v_layout)
SECTIONS
{
    .text.vstr_early : {
        *(.vstr_early)
        /* Keep the scalar copy exit within one 64-byte line. */
        . = ALIGN(64) + 32;
        *(.vstr_early.copy)
        *(.vstr_early.bulk)
        . = ALIGN(16);
        *(.vstr_early.workloads)
        *(.vstr_early.names)
        . = ALIGN(16);
        *(.vstr_early.fp)
        . = ALIGN(16);
    } > DDR
}

ASSERT(ADDR(.text.vstr_early) + SIZEOF(.text.vstr_early) + 0x10000 <= _heap_start,
       "string code must leave at least 64 KiB of DDR stack")
