# FP squash and load-use hazards, each repeated 256 times.
# A squashed FLD must neither update f1 nor forward its value.

    .section .init
    .option push
    .option norelax
    .globl _start

_start:
    .option norvc           # 32-bit encodings for setup

    la      sp, _stack_top

    lui     s0, 0x40000     # UART base, callee-saved so it survives the helper calls

    # Enable the FP unit: FS=Dirty in mstatus
    li      t0, (3 << 13)
    csrs    mstatus, t0

    li      s1, 0           # pass count
    li      s2, 0           # fail count

    la      a0, msg_header
    jal     ra, print_string

    # =========================================
    # Test 1A: Squashed FLD via taken branch
    # =========================================
    la      a0, msg_test1a
    jal     ra, print_string

    li      t6, 256
test1a_loop:
    la      t0, data_three
    fld     f1, 0(t0)

    la      t1, data_one

    beq     x0, x0, test1a_target
test1a_wrong_fld:
    fld     f1, 0(t1)        # must be squashed
    nop
    nop

test1a_target:
    nop
    nop

    # f2 = f1 + f1, expect 6.0
    fadd.d  f2, f1, f1
    fmv.x.d t2, f2
    li      t3, 0x4018000000000000
    bne     t2, t3, test1a_fail
    fmv.x.d t2, f1
    li      t3, 0x4008000000000000  # 3.0, unchanged by the wrong-path FLD
    bne     t2, t3, test1a_fail
    addi    t6, t6, -1
    bnez    t6, test1a_loop

test1a_pass:
    addi    s1, s1, 1
    la      a0, msg_ok
    jal     ra, print_string
    j       test1b_start

test1a_fail:
    addi    s2, s2, 1
    la      a0, msg_fail
    jal     ra, print_string
    j       test1b_start

    # =========================================
    # Test 1B: Squashed FLD via JAL
    # =========================================
test1b_start:
    la      a0, msg_test1b
    jal     ra, print_string

    li      t6, 256
test1b_loop:
    la      t0, data_three
    fld     f1, 0(t0)

    la      t1, data_one

    jal     x0, test1b_target
test1b_wrong_fld:
    fld     f1, 0(t1)        # must be squashed
    nop
    nop

test1b_target:
    nop
    nop

    # f2 = f1 + f1, expect 6.0
    fadd.d  f2, f1, f1
    fmv.x.d t2, f2
    li      t3, 0x4018000000000000
    bne     t2, t3, test1b_fail
    fmv.x.d t2, f1
    li      t3, 0x4008000000000000  # 3.0, unchanged by the wrong-path FLD
    bne     t2, t3, test1b_fail
    addi    t6, t6, -1
    bnez    t6, test1b_loop

test1b_pass:
    addi    s1, s1, 1
    la      a0, msg_ok
    jal     ra, print_string
    j       test2a_start

test1b_fail:
    addi    s2, s2, 1
    la      a0, msg_fail
    jal     ra, print_string
    j       test2a_start

    # =========================================
    # Test 2A: Load-use hazard + forward stall (FSGNJ)
    # =========================================
test2a_start:
    la      a0, msg_test2a
    jal     ra, print_string

    li      t6, 256
test2a_loop:
    fmv.d.x f8, zero         # a missing FSGNJ must fail on any iteration
    # Seed f1 with a distinct value (4.0) to detect stale use
    la      t0, data_four
    fld     f1, 0(t0)

    # Operands for the single-cycle FP op below
    la      t1, data_one_point_five
    fld     f3, 0(t1)
    la      t2, data_minus_two_point_five
    fld     f4, 0(t2)

    # Single-cycle FSGNJ.D writes f8 just before the load-use pair
    fsgnj.d f8, f3, f4

    # Load-use hazard (FLD immediately followed by FADD.D)
    la      t3, data_one
    fld     f1, 0(t3)
    fadd.d  f2, f1, f1

    # Expect 2.0 (1.0 + 1.0)
    fmv.x.d t4, f2
    li      t5, 0x4000000000000000
    bne     t4, t5, test2a_fail
    fmv.x.d t4, f8
    li      t5, 0xbff8000000000000  # -1.5
    bne     t4, t5, test2a_fail
    addi    t6, t6, -1
    bnez    t6, test2a_loop

test2a_pass:
    addi    s1, s1, 1
    la      a0, msg_ok
    jal     ra, print_string
    j       test2b_start

test2a_fail:
    addi    s2, s2, 1
    la      a0, msg_fail
    jal     ra, print_string
    j       test2b_start

    # =========================================
    # Test 2B: Load-use hazard + forward stall (FADD deps)
    # =========================================
test2b_start:
    la      a0, msg_test2b
    jal     ra, print_string

    li      t6, 256
test2b_loop:
    # Seed f1 with a distinct value (4.0) to detect stale use
    la      t0, data_four
    fld     f1, 0(t0)

    # Operands for two dependent FADD.D operations
    la      t1, data_one
    fld     f3, 0(t1)
    la      t2, data_two
    fld     f4, 0(t2)

    # f8 = 1.0 + 2.0 = 3.0, then f9 = f8 + 1.0 = 4.0
    fadd.d  f8, f3, f4
    fadd.d  f9, f8, f3

    # Load-use hazard (FLD immediately followed by FADD.D)
    la      t3, data_one
    fld     f1, 0(t3)
    fadd.d  f2, f1, f1

    # Expect 2.0 (1.0 + 1.0)
    fmv.x.d t4, f2
    li      t5, 0x4000000000000000
    bne     t4, t5, test2b_fail
    fmv.x.d t4, f8
    li      t5, 0x4008000000000000  # 3.0
    bne     t4, t5, test2b_fail
    fmv.x.d t4, f9
    li      t5, 0x4010000000000000  # 4.0
    bne     t4, t5, test2b_fail
    addi    t6, t6, -1
    bnez    t6, test2b_loop

test2b_pass:
    addi    s1, s1, 1
    la      a0, msg_ok
    jal     ra, print_string
    j       tests_done

test2b_fail:
    addi    s2, s2, 1
    la      a0, msg_fail
    jal     ra, print_string

    # =========================================
    # Summary
    # =========================================
tests_done:
    bnez    s2, some_failed
    li      t0, 4
    bne     s1, t0, some_failed
    la      a0, msg_all_pass
    jal     ra, print_string
    la      a0, msg_marker
    jal     ra, print_string
    j       done

some_failed:
    la      a0, msg_some_fail
    jal     ra, print_string

    .option rvc
done:
    c.j     done

# =========================================
# Helper: print a null-terminated string
# a0 = pointer to string, s0 = UART base
# =========================================
    .option norvc
    .balign 4
print_string:
    mv      t2, a0
1:
    lb      t1, 0(t2)
    beqz    t1, 2f
    sb      t1, 0(s0)
    addi    t2, t2, 1
    j       1b
2:
    .option rvc
    c.jr    ra
    .option norvc

    .option pop

# =========================================
# String data
# =========================================
    .section .rodata
msg_header:
    .asciz "=== FPU Assembly Test ===\n"
msg_test1a:
    .asciz "Test 1A: Squashed FLD (branch)... "
msg_test1b:
    .asciz "Test 1B: Squashed FLD (JAL)... "
msg_test2a:
    .asciz "Test 2A: Load-use + forward stall (FSGNJ)... "
msg_test2b:
    .asciz "Test 2B: Load-use + forward stall (FADD deps)... "
msg_ok:
    .asciz "OK\n"
msg_fail:
    .asciz "FAIL\n"
msg_all_pass:
    .asciz "\n=== All Tests Passed ===\n"
msg_some_fail:
    .asciz "\n=== SOME TESTS FAILED ===\n<<FAIL>>\n"
msg_marker:
    .asciz "<<PASS>>\n"

    .balign 8
# =========================================
# FP constants (double-precision)
# =========================================
data_one:
    .dword 0x3FF0000000000000    # 1.0

data_two:
    .dword 0x4000000000000000    # 2.0

data_three:
    .dword 0x4008000000000000    # 3.0

data_four:
    .dword 0x4010000000000000    # 4.0

data_one_point_five:
    .dword 0x3FF8000000000000    # 1.5

data_minus_two_point_five:
    .dword 0xC004000000000000    # -2.5

# =========================================
# Stack
# =========================================
    .section .bss
    .align 4
stack_bottom:
    .space 512
_stack_top:
