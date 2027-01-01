# RV64 atomic-operation tests. Check returned values and memory with
# 64-bit patterns that expose truncation and unintended sign extension.
# print_string clobbers t1/t2; keep persistent values in s-registers:
# s0 = UART base, s1 = &amo_cell.
#
# With the assembler symbol FROST_PURECAP the program is RVY purecap code
# (sw/common/standalone_asm_purecap.mk): s0, s1 and the string pointers are
# capabilities derived from PCC, which is the root capability at reset.

    .ifdef FROST_PURECAP
    .macro PTR_LA rd, sym       # pointer to a symbol
    lly     \rd, \sym
    .endm
    .macro PTR_MV rd, rs        # copy a pointer
    ymv     \rd, \rs
    .endm
    .macro PTR_ADDI rd, rs, imm # advance a pointer
    yaddi   \rd, \rs, \imm
    .endm
    .else
    .macro PTR_LA rd, sym
    la      \rd, \sym
    .endm
    .macro PTR_MV rd, rs
    mv      \rd, \rs
    .endm
    .macro PTR_ADDI rd, rs, imm
    addi    \rd, \rs, \imm
    .endm
    .endif

    .section .init
    .option push
    .option norelax
    .globl _start

_start:
    # UART base for print_string
    .ifdef FROST_PURECAP
    .ifdef FROST_PURECAP_HYBRID
    ymodeswy                    # hybrid reset starts in Integer Pointer Mode
    .endif
    auipc   s0, 0               # PCC
    lui     t0, 0x40000
    yaddrw  s0, s0, t0          # the same authority at the UART's address
    .else
    lui     s0, 0x40000
    .endif

    PTR_LA  a0, msg_header
    jal     ra, print_string

    PTR_LA  s1, amo_cell

    # =========================================================
    # Test 1: AMOSWAP.D returns old, stores new
    # =========================================================
    li      t3, 0x1122334455667788
    sd      t3, 0(s1)
    li      t4, 0x99aabbccddeeff00
    amoswap.d t5, t4, (s1)
    li      t6, 0x1122334455667788
    bne     t5, t6, fail        # old value returned
    ld      t5, 0(s1)
    bne     t5, t4, fail        # new value stored
    PTR_LA  a0, msg_ok1
    jal     ra, print_string

    # =========================================================
    # Test 2: AMOADD.D, 64-bit carry across bit 31
    # =========================================================
    li      t3, 0x00000000FFFFFFFF
    sd      t3, 0(s1)
    li      t4, 1
    amoadd.d t5, t4, (s1)
    bne     t5, t3, fail        # old value
    ld      t5, 0(s1)
    li      t6, 0x0000000100000000  # a W add would sext32-wrap to 0
    bne     t5, t6, fail
    PTR_LA  a0, msg_ok2
    jal     ra, print_string

    # =========================================================
    # Test 3: AMOAND.D / AMOOR.D / AMOXOR.D across all 64 bits
    # =========================================================
    li      t3, 0xF0F0F0F0F0F0F0F0
    sd      t3, 0(s1)
    li      t4, 0xFF00FF00FF00FF00
    amoand.d t5, t4, (s1)
    bne     t5, t3, fail
    ld      t5, 0(s1)
    li      t6, 0xF000F000F000F000
    bne     t5, t6, fail
    li      t4, 0x0F0F0F0F0F0F0F0F
    amoor.d t5, t4, (s1)
    bne     t5, t6, fail
    ld      t5, 0(s1)
    li      t6, 0xFF0FFF0FFF0FFF0F
    bne     t5, t6, fail
    li      t4, -1
    amoxor.d t5, t4, (s1)
    bne     t5, t6, fail
    ld      t5, 0(s1)
    li      t6, 0x00F000F000F000F0
    bne     t5, t6, fail
    PTR_LA  a0, msg_ok3
    jal     ra, print_string

    # =========================================================
    # Test 4: AMOMIN.D / AMOMAX.D, signed compares with 64-bit negatives
    # =========================================================
    # Reset the cell for each selection and check both XLEN-wide results.
    .macro check_select op, old, operand, expected
    li      t3, \old
    sd      t3, 0(s1)
    li      t4, \operand
    \op     t5, t4, (s1)
    bne     t5, t3, fail
    ld      t5, 0(s1)
    li      t6, \expected
    bne     t5, t6, fail
    .endm

    .macro check_order min_op, max_op, lo, hi
    check_select \min_op, \lo, \hi, \lo
    check_select \min_op, \hi, \lo, \lo
    check_select \max_op, \lo, \hi, \hi
    check_select \max_op, \hi, \lo, \hi
    .endm

    check_order amomin.d, amomax.d, -5, 3
    check_order amomin.d, amomax.d, 0x8000000000000001, 3
    check_order amomin.d, amomax.d, 3, 0x0000000100000000
    PTR_LA  a0, msg_ok4
    jal     ra, print_string

    # =========================================================
    # Test 5: AMOMINU.D / AMOMAXU.D, unsigned with the top bit set
    # =========================================================
    check_order amominu.d, amomaxu.d, 3, 0x8000000000000001
    check_order amominu.d, amomaxu.d, 3, 0x0000000100000000
    check_order amominu.d, amomaxu.d, 7, 0xFFFFFFFF00000000
    PTR_LA  a0, msg_ok5
    jal     ra, print_string

    # =========================================================
    # Test 6: LR.D / SC.D success pair
    # =========================================================
    li      t3, 0x5A5A5A5A5A5A5A5A
    sd      t3, 0(s1)
    lr.d    t5, (s1)
    bne     t5, t3, fail
    li      t4, 0xA5A5A5A5A5A5A5A5
    sc.d    t6, t4, (s1)
    bnez    t6, fail            # success -> rc 0
    ld      t5, 0(s1)
    bne     t5, t4, fail
    PTR_LA  a0, msg_ok6
    jal     ra, print_string

    # =========================================================
    # Test 7: SC.D without a reservation must fail
    # =========================================================
    li      t3, 0x0123456789ABCDEF
    sd      t3, 0(s1)
    li      t4, 0xDEADDEADDEADDEAD
    sc.d    t6, t4, (s1)        # no LR before this
    beqz    t6, fail            # must report failure
    ld      t5, 0(s1)
    bne     t5, t3, fail        # memory untouched
    PTR_LA  a0, msg_ok7
    jal     ra, print_string

    # =========================================================
    # Test 8: AMOADD.W on the low word of a dword cell
    # =========================================================
    li      t3, 0x11111111FFFFFFFF
    sd      t3, 0(s1)
    li      t4, 1
    amoadd.w t5, t4, (s1)       # old low word 0xFFFFFFFF -> sext32 = -1
    li      t6, -1
    bne     t5, t6, fail
    ld      t5, 0(s1)
    li      t6, 0x1111111100000000  # low word wrapped, high word untouched
    bne     t5, t6, fail
    PTR_LA  a0, msg_ok8
    jal     ra, print_string

    # =========================================================
    # All tests passed
    # =========================================================
    PTR_LA  a0, msg_pass
    jal     ra, print_string
done:
    j       done

fail:
    PTR_LA  a0, msg_fail
    jal     ra, print_string
fail_loop:
    j       fail_loop

# =========================================================
# Helper: print NUL-terminated string (clobbers t1/t2)
# =========================================================
print_string:
    PTR_MV  t2, a0
1:  lb      t1, 0(t2)
    beqz    t1, 2f
    sb      t1, 0(s0)
    PTR_ADDI t2, t2, 1
    j       1b
2:  ret

    .option pop

    .section .rodata
msg_header:
    .asciz "RV64 AMO: "
msg_ok1:
    .asciz "ok1 "
msg_ok2:
    .asciz "ok2 "
msg_ok3:
    .asciz "ok3 "
msg_ok4:
    .asciz "ok4 "
msg_ok5:
    .asciz "ok5 "
msg_ok6:
    .asciz "ok6 "
msg_ok7:
    .asciz "ok7 "
msg_ok8:
    .asciz "ok8 "
msg_pass:
    .asciz "\n<<PASS>>\n"
msg_fail:
    .asciz "\n<<FAIL>>\n"

    .section .data
    .align 3
amo_cell:
    .dword 0
