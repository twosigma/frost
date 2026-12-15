# C Extension (Compressed Instructions) Test
#
# Exercises calls and returns through a mix of 32-bit and 16-bit
# instructions. The callees record visits in order and save the link PCs.
#
# RV64C reinterprets several RV32C encodings: C.JAL's slot becomes C.ADDIW,
# and C.FLW/C.FSW (+SP forms) become C.LD/C.SD (+SP forms), with C.SUBW and
# C.ADDW added. Ordinary loads and stores cross-check the compressed
# memory operations. A wrong result prints <<FAIL>> and halts.

    .section .init
    .option push
    .option norelax
    .globl _start

_start:
    .option norvc           # Force 32-bit for setup

    la      sp, _stack_top

    # UART base in s0: callee-saved, so it survives the calls below.
    lui     s0, 0x40000

    la      s1, visits          # next record
    la      s2, visits_end
    mv      t0, s1
1:  sd      zero, 0(t0)         # discard records from a preceding boot
    addi    t0, t0, 8
    bne     t0, s2, 1b

    la      a0, msg_header
    jal     ra, print_string

    # =========================================
    # Test 1: Basic 32-bit JAL
    # =========================================
    la      a0, msg_test1
    jal     ra, print_string
    li      a6, 1
    jal     ra, simple_func     # 32-bit JAL
.Lafter_basic:
    li      a0, 1
    jal     ra, check_visits
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # Test 2: C.ADDIW, which reuses the C.JAL encoding slot
    # =========================================
    la      a0, msg_test2
    jal     ra, print_string
    li      a1, 0x7fffffff      # +imm wraps into the sign bit
    .option rvc
    c.addiw a1, 1               # sext32(0x7fffffff + 1) = 0xffffffff80000000
    .option norvc
    li      a2, -0x80000000     # sign-extended 64-bit expectation
    bne     a1, a2, test_fail
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # Test 3: Nested calls with mixed sizes
    # =========================================
    la      a0, msg_test3
    jal     ra, print_string
    jal     ra, nested_func
.Lafter_nested:
    li      a0, 4
    jal     ra, check_visits
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # Test 4: C.LD/C.SD and C.LDSP/C.SDSP round trips and ordinary accesses
    # =========================================
    la      a0, msg_test4
    jal     ra, print_string
    la      a1, scratch64       # a1 = x11, in the x8-x15 range C.LD/C.SD encodes
    li      a2, 0xdeadbeefcafe0123
    sd      zero, 0(a1)
    .option rvc
    c.sd    a2, 0(a1)
    c.ld    a3, 0(a1)
    .option norvc
    bne     a3, a2, test_fail
    ld      a3, 0(a1)
    bne     a3, a2, test_fail

    addi    sp, sp, -16
    li      a4, 0x0123456789abcdef
    sd      zero, 8(sp)
    .option rvc
    c.sdsp  a4, 8(sp)
    c.ldsp  a5, 8(sp)
    .option norvc
    bne     a5, a4, test_fail
    ld      a5, 8(sp)
    bne     a5, a4, test_fail

    # The ordinary stores change both locations before the compressed loads.
    sd      a4, 0(a1)
    sd      a2, 8(sp)
    .option rvc
    c.ld    a3, 0(a1)
    c.ldsp  a5, 8(sp)
    .option norvc
    addi    sp, sp, 16
    bne     a3, a4, test_fail
    bne     a5, a2, test_fail
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # Test 5: C.JALR (compressed indirect)
    # =========================================
    la      a0, msg_test5
    jal     ra, print_string
    la      a1, simple_func
    li      a6, 5
    .option rvc
    c.jalr  a1
.Lafter_indirect:
    .option norvc
    li      a0, 5
    jal     ra, check_visits
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # Test 6: C.SUBW / C.ADDW
    # =========================================
    la      a0, msg_test6
    jal     ra, print_string
    li      a1, 0x100000001     # high bits must be ignored by the W ops
    li      a2, 2
    .option rvc
    c.addw  a1, a2              # sext32(1 + 2) = 3
    .option norvc
    li      a3, 3
    bne     a1, a3, test_fail
    li      a1, 0x200000000     # low word 0
    li      a2, 1
    .option rvc
    c.subw  a1, a2              # sext32(0 - 1) = -1 (all-ones)
    .option norvc
    li      a3, -1
    bne     a1, a3, test_fail
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # All tests passed
    # =========================================
    la      a0, msg_pass
    jal     ra, print_string
    la      a0, msg_marker
    jal     ra, print_string

    .option rvc
done:
    c.j     done
    .option norvc

# =========================================
# Failure sink: print <<FAIL>> and halt
# =========================================
    .balign 4
test_fail:
    la      a0, msg_fail
    jal     ra, print_string
fail_loop:
    j       fail_loop

# =========================================
# Helper: Print null-terminated string
# Input: a0 = pointer to string
# =========================================
    .balign 4
print_string:
    mv      t2, a0              # Save string pointer
1:
    lb      t1, 0(t2)           # Load character
    beqz    t1, 2f              # Exit if null
    sb      t1, 0(s0)           # Write to UART
    addi    t2, t2, 1           # Next character
    j       1b
2:
    .option rvc
    c.jr    ra
    .option norvc

    .macro record_visit
    bgeu    s1, s2, test_fail
    sd      a6, 0(s1)
    sd      ra, 8(s1)
    addi    s1, s1, 16
    .endm

# Compare the exact visit count and all (ID, link PC) records so far.
    .balign 4
check_visits:
    la      t0, visits
    slli    t2, a0, 4
    add     t2, t0, t2
    bne     s1, t2, test_fail
    la      t1, expected_visits
1:  ld      t2, 0(t0)
    ld      t3, 0(t1)
    bne     t2, t3, test_fail
    ld      t2, 8(t0)
    ld      t3, 8(t1)
    bne     t2, t3, test_fail
    addi    t0, t0, 16
    addi    t1, t1, 16
    bne     t0, s1, 1b
    ret

    .balign 4
simple_func:
    record_visit
    .option rvc
    c.jr    ra
    .option norvc

# =========================================
# Nested function: calls simple_func twice. Both calls are plain 32-bit
# JALs, because C.JAL does not exist at rv64.
# =========================================
    .balign 4
nested_func:
    li      a6, 2
    record_visit
    addi    sp, sp, -16
    sd      ra, 8(sp)

    li      a6, 3
    jal     ra, simple_func
.Lafter_inner_first:

    li      a6, 4
    jal     ra, simple_func
.Lafter_inner_second:

    ld      ra, 8(sp)
    addi    sp, sp, 16
    .option rvc
    c.jr    ra
    .option norvc

    .option pop

# =========================================
# String data
# =========================================
    .section .rodata
    .balign 8
expected_visits:
    .dword 1, .Lafter_basic
    .dword 2, .Lafter_nested
    .dword 3, .Lafter_inner_first
    .dword 4, .Lafter_inner_second
    .dword 5, .Lafter_indirect
msg_header:
    .asciz "=== C Extension Test ===\n"
msg_test1:
    .asciz "Test 1: 32-bit JAL... "
msg_test2:
    .asciz "Test 2: C.ADDIW... "
msg_test3:
    .asciz "Test 3: Nested calls... "
msg_test4:
    .asciz "Test 4: C.LD/C.SD (+SP)... "
msg_test5:
    .asciz "Test 5: C.JALR... "
msg_test6:
    .asciz "Test 6: C.SUBW/C.ADDW... "
msg_ok:
    .asciz "OK\n"
msg_pass:
    .asciz "\n=== All Tests Passed ===\n"
msg_fail:
    .asciz "\n<<FAIL>>\n"
msg_marker:
    .asciz "<<PASS>>\n"

# =========================================
# Scratch + stack
# =========================================
    .section .data
    .align 3
scratch64:
    .dword 0

    .section .bss
    .balign 8
visits:
    .space 5 * 16
visits_end:
    .align 4
stack_bottom:
    .space 512
_stack_top:
