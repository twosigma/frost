/* Append string code after the original DDR program and data. The common
 * script reserves the stack above .ddr_heap without advancing its location
 * counter; the new section uses the bottom of that reservation. Original
 * data addresses, the stack top, and heap bounds remain unchanged. */
INCLUDE ../../common/link_ddr.ld

EXTERN(memcpy_rvv_layout memmove_rvv_layout memset_rvv_layout
       memcmp_rvv_layout strlen_rvv_layout strchr_rvv_layout strcpy_rvv_layout
       compare_v_layout strlen_v_layout strchr_v_layout strcpy_v_layout)
SECTIONS
{
    .text.vstr_early : {
        *(.vstr_early.memory)
        *(.vstr_early)
        /* Keep the scalar copy exit within one 64-byte line. */
        . = ALIGN(64) + 32;
        *(.vstr_early.copy)
        *(.vstr_early.bulk)
        . = ALIGN(16);
    } > DDR
    /* Reserve the first 64 KiB for string bodies so their size cannot move
     * the additional integer implementations. Existing entries stay fixed. */
    .text.vdot_acc2 ALIGN(ADDR(.text.vstr_early) + 0x10000, 0x1000) : {
        *(.vdot_acc2)
        . = ALIGN(16);
    } > DDR
}

ASSERT(ADDR(.text.vstr_early) + SIZEOF(.text.vstr_early) + 0x10000 <= _heap_start,
       "string code must leave at least 64 KiB of DDR stack")

ASSERT(ADDR(.text.vstr_early) + SIZEOF(.text.vstr_early) <= ADDR(.text.vdot_acc2),
       "string and integer extensions must not overlap")
ASSERT(ADDR(.text.vdot_acc2) + SIZEOF(.text.vdot_acc2) + 0x10000 <= _heap_start,
       "integer code must leave at least 64 KiB of DDR stack")
