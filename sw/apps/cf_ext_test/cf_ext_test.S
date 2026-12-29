/*
 *    Copyright 2026 Two Sigma Open Source, LLC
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

# Compressed Double-Precision FP (Zcd) Extension Test
#
# Zcf is RV32-only: RV64 uses those encodings for C.LD and C.SD, including
# stack-pointer forms. This app tests Zcd with register and stack bases.
#
# Prints <<PASS>> on success. A failing subtest prints FAIL with its name and
# then <<FAIL>>, and stops.

    .section .init
    .option push
    .option norelax
    .globl _start

_start:
    .option norvc           # Force 32-bit for setup

    la      sp, _stack_top

    # UART base in s0: callee-saved, so it survives the calls below.
    lui     s0, 0x40000

    # Data base in s1 = x9, inside the register range the compressed
    # loads and stores can encode.
    la      s1, data_base

    la      a0, msg_header
    jal     ra, print_string

    # =========================================
    # Test 3: C.FLD / C.FSD (compressed regs)
    # =========================================
    la      a0, msg_test3
    jal     ra, print_string
    li      t4, 0x0123456789ABCDEF
    sd      t4, 8(s1)
    # Clear the destination and fs0 so a dropped instruction cannot reuse
    # a previous run's result.
    sd      zero, 16(s1)
    fmv.d.x fs0, zero
    .option rvc
    c.fld   fs0, 8(s1)       # f8 from [s1 + 8]
    .option norvc
    fmv.x.d t2, fs0
    bne     t2, t4, fail_test3

    # Give C.FSD a separate source value to check its register selection.
    li      t5, 0x0FEDCBA987654321
    fmv.d.x fs0, t5
    .option rvc
    c.fsd   fs0, 16(s1)      # store to [s1 + 16]
    .option norvc
    ld      t3, 16(s1)
    bne     t3, t5, fail_test3
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # Test 4: C.FLDSP / C.FSDSP (sp base)
    # =========================================
    la      a0, msg_test4
    jal     ra, print_string
    addi    sp, sp, -32
    li      t4, 0x5A5A5A5AA5A5A5A5
    sd      t4, 0(sp)
    sd      zero, 8(sp)
    fmv.d.x fs1, zero
    .option rvc
    c.fldsp fs1, 0(sp)       # f9 from [sp + 0]
    .option norvc
    fmv.x.d t2, fs1

    li      t5, 0xA5A5A5A55A5A5A5A
    fmv.d.x fs1, t5
    .option rvc
    c.fsdsp fs1, 8(sp)       # store to [sp + 8]
    .option norvc
    ld      t3, 8(sp)
    addi    sp, sp, 32
    bne     t2, t4, fail_test4
    bne     t3, t5, fail_test4
    la      a0, msg_ok
    jal     ra, print_string

    # =========================================
    # All tests passed
    # =========================================
    la      a0, msg_pass
    jal     ra, print_string
    la      a0, msg_marker
    jal     ra, print_string

done:
    .option rvc
    c.j     done

fail_test3:
    .option norvc
    la      a0, msg_fail3
    jal     ra, print_string
    j       fail_marker

fail_test4:
    la      a0, msg_fail4
    jal     ra, print_string

fail_marker:
    la      a0, msg_fail_marker
    jal     ra, print_string
    j       done

# =========================================
# Helper: Print null-terminated string
# Input: a0 = pointer to string
# =========================================
    .option norvc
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

    .option pop

# =========================================
# String data
# =========================================
    .section .rodata
msg_header:
    .asciz "=== C.F Extension Test ===\n"
msg_test3:
    .asciz "Test 3: C.FLD/C.FSD... "
msg_test4:
    .asciz "Test 4: C.FLDSP/C.FSDSP... "
msg_ok:
    .asciz "OK\n"
msg_fail3:
    .asciz "FAIL (C.FLD/C.FSD)\n"
msg_fail4:
    .asciz "FAIL (C.FLDSP/C.FSDSP)\n"
msg_pass:
    .asciz "\n=== All Tests Passed ===\n"
msg_marker:
    .asciz "<<PASS>>\n"
msg_fail_marker:
    .asciz "<<FAIL>>\n"

# =========================================
# Test data
# =========================================
    .section .bss
    .align 4
data_base:
    .space 24

# =========================================
# Stack
# =========================================
    .section .bss
    .align 4
stack_bottom:
    .space 512
_stack_top:
