//    Copyright (c) 2026 John Goodacre.
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

// pairsoak (tests/purecap) in integer pointer mode with a finite ddc. Each
// round draws a copy of a base register, an access through the copy and a word
// offset, and also whether ddc reaches the data. ddc alone authorises the
// access, at the address in the copy: the source register holds a capability
// for the data in every round, and neither that nor the kind of copy counts.
#include "rvy_test.h"

#define ROUNDS 1024
#define BUFFER DDR_SCRATCH
#define DATA DDR_SCRATCH2
#define COPIES 11                       // in "copies" below
#define ACCESSES 10                     // in "accesses"
#define ACCESSES_LOAD 5                 // the first ones take the load fault

    TEST_BEGIN "h_pairsoak: random copies and accesses under a finite ddc"
    j       start

    // The instructions, one word each.
    .balign 8
copies:
    ymv     a3, s2
    yaddi   a3, s2, 0
    .4byte  0x86ca0001              // c.nop; c.mv a3, s2
    .4byte  0x00090693              // addi a3, s2, 0
    .4byte  0x000906b3              // add a3, s2, x0
    .4byte  0x012006b3              // add a3, x0, s2
    ori     a3, s2, 0
    or      a3, s2, zero
    xor     a3, zero, s2
    slli    a3, s2, 0
    sub     a3, s2, zero
    .balign 8
accesses:
    ld      a4, 0(a3)
    lw      a4, 0(a3)
    lbu     a4, 0(a3)
    ly      a4, 0(a3)
    lr.d    a4, (a3)
    sd      zero, 0(a3)
    sb      zero, 0(a3)
    sy      zero, 0(a3)
    amoadd.d a4, zero, (a3)
    amoswap.w a4, zero, (a3)

start:
    MKCAP   s2, DATA, 0x100
    li      s4, DATA
    li      s3, BUFFER
    // The two values of ddc: 256 bytes that hold the data, or that end there.
    MKCAP   s1, DATA - 0x40, 0x100
    MKCAP   a2, DATA - 0x100, 0x100
    li      s0, ROUNDS              // rounds left
    li      a5, 0x9e3779b97f4a7c15  // the sequence
    li      a6, 0                   // runs with a wrong result
    li      a7, 0                   // runs that had to fault
round:
    slli    t0, a5, 13
    xor     a5, a5, t0
    srli    t0, a5, 7
    xor     a5, a5, t0
    slli    t0, a5, 17
    xor     a5, a5, t0
    // t3 = the copy's index, t4 = the access's, t5 = the word offset.
    srli    t3, a5, 8
    li      t0, COPIES
    remu    t3, t3, t0
    srli    t4, a5, 24
    li      t0, ACCESSES
    remu    t4, t4, t0
    andi    t5, a5, 3
    // Four words of NOP, the pair at the offset, and a return.
    li      t0, 0x13
    sw      t0, 0(s3)
    sw      t0, 4(s3)
    sw      t0, 8(s3)
    slli    t1, t5, 2
    add     t6, s3, t1
    LADDR   t1, copies
    slli    t2, t3, 2
    add     t1, t1, t2
    lw      t2, 0(t1)
    sw      t2, 0(t6)
    LADDR   t1, accesses
    slli    t2, t4, 2
    add     t1, t1, t2
    lw      t2, 0(t1)
    sw      t2, 4(t6)
    li      t2, 0x00008067          // ret
    sw      t2, 8(t6)
    fence.i
    // The expected cause in t5, and the round's ddc in t2.
    li      t5, -1
    ymv     t2, s1
    srli    t0, a5, 40
    andi    t0, t0, 1
    beqz    t0, 1f
    ymv     t2, a2
    li      t5, CAUSE_CHERI_LOAD
    addi    a7, a7, 2
    li      t0, ACCESSES_LOAD
    bltu    t4, t0, 1f
    li      t5, CAUSE_CHERI_STORE
1:  li      t4, 2                   // runs of this pair
2:  TRAP_ARM 3f
    csrw    CSR_DDC, t2
    jalr    ra, 0(s3)
3:  csrw    CSR_DDC, gp
    bne     s8, t5, 4f
    li      t0, -1
    beq     t5, t0, 5f
    beq     s9, s4, 5f
4:  addi    a6, a6, 1
5:  addi    t4, t4, -1
    bnez    t4, 2b
    addi    s0, s0, -1
    bnez    s0, round
    mv      s0, a6
    CHECK_EQ "runs with a wrong result", s0, 0
    sltu    s0, zero, a7
    CHECK_EQ "some runs had to fault", s0, 1
    TEST_END
