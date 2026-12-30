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

// Cause 36 (CHERI store/AMO page fault): under Sv39 a tagged capability
// stored through a page whose PTE lacks the capability bit (PTE bit 58)
// faults with the virtual address in xtval; a capability loaded through such
// a page loses its tag. This is base RVY: Svyrg is present but its enable
// (sstatus.YRGE) stays 0, so cause 35 cannot be raised; the Svyrg programs
// are svyrg_*.S.
#include "rvy_test.h"
#define PTE_FLAGS 0xcf                      /* V R W X A D, supervisor */
#define PTE_Y     (1 << 58)
#define VA_NOY    0x80100000                /* identity, PTE without Y */
#define VA_Y      0xc0100000                /* the same memory, PTE with Y */

    TEST_BEGIN "pte: cause 36, capability bit of the PTE"

    // Four 1 GiB leaves: 0 (code, RAM), 0x4000_0000 (console) and
    // 0xc000_0000 -> 0x8000_0000 with Y; 0x8000_0000 identity without Y.
    PT_AT   s1
    li      t2, PTE_FLAGS | PTE_Y
    sd      t2, 0(s1)
    li      t2, (0x40000 << 10) | PTE_FLAGS | PTE_Y
    sd      t2, 8(s1)
    li      t2, (0x80000 << 10) | PTE_FLAGS
    sd      t2, 16(s1)
    li      t2, (0x80000 << 10) | PTE_FLAGS | PTE_Y
    sd      t2, 24(s1)
    srli    t2, s1, 12
    li      t3, 8 << 60
    or      t2, t2, t3
    csrw    CSR_SATP, t2
    csrr    a3, CSR_SATP
    CHECK_RR "satp holds Sv39", a3, t2

    MKCAP   s2, DDR_SCRATCH, 0x100          // the capability stored
    CAPAT   s3, VA_NOY + 0x1000
    CAPAT   s4, VA_Y + 0x1000
    yhir    a7, s2
    yhiw    a6, s2, a7                      // untagged copy
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    // With the capability bit: store and load keep the tag.
    TRAP_ARM 1f
    sy      s2, 0(s4)
1:  CHECK_NO_TRAP "S: sy tagged, PTE.Y = 1"
    ly      a3, 0(s4)
    yeq     s0, a3, s2
    CHECK_EQ "S: ly, PTE.Y = 1: tag kept", s0, 1
    // The same memory through the page without the bit: the load succeeds
    // and the tag is cleared.
    TRAP_ARM 1f
    ly      a3, 0(s3)
1:  CHECK_NO_TRAP "S: ly, PTE.Y = 0"
    ytagr   s0, a3
    CHECK_EQ "S: ly, PTE.Y = 0: tag clear", s0, 0
    yhir    a4, a3
    CHECK_RR "S: ly, PTE.Y = 0: bits kept", a4, a7
    // A tagged store through it faults; an untagged one does not.
    TRAP_ARM 1f
2:  sy      s2, 16(s3)
1:  CHECK_TRAP "S: sy tagged, PTE.Y = 0", CAUSE_CHERI_PTE_STORE
    yaddi   t4, s3, 16
    CHECK_TVAL_R "S: sy tagged, PTE.Y = 0", t4
    LADDR   t5, 2b
    CHECK_RR "S: sy tagged, PTE.Y = 0: mepc", s10, t5
    TRAP_ARM 1f
    sy      a6, 16(s3)
1:  CHECK_NO_TRAP "S: sy untagged, PTE.Y = 0"
    TRAP_ARM 1f
    sd      zero, 32(s3)
1:  CHECK_NO_TRAP "S: sd, PTE.Y = 0"
    // Atomics.
    TRAP_ARM 1f
    amoswap.y a3, s2, (s3)
1:  CHECK_TRAP "S: amoswap.y tagged, PTE.Y = 0", CAUSE_CHERI_PTE_STORE
    CHECK_TVAL_R "S: amoswap.y tagged, PTE.Y = 0", s3
    ly      a3, 0(s4)
    yeq     s0, a3, s2
    CHECK_EQ "S: faulting amoswap.y stored nothing", s0, 1
    TRAP_ARM 1f
    amoswap.y a3, a6, (s3)
1:  CHECK_NO_TRAP "S: amoswap.y untagged, PTE.Y = 0"
    ytagr   s0, a3
    CHECK_EQ "S: amoswap.y, PTE.Y = 0: loaded tag clear", s0, 0
    sy      s2, 0(s4)
    lr.y    a3, (s3)
    ytagr   s0, a3
    CHECK_EQ "S: lr.y, PTE.Y = 0: loaded tag clear", s0, 0
    TRAP_ARM 1f
    sc.y    a4, s2, (s3)
1:  CHECK_TRAP "S: sc.y tagged, PTE.Y = 0", CAUSE_CHERI_PTE_STORE
    // A store whose authority lacks C carries no tag: no fault.
    li      t2, PERM_C
    ypermc  a5, s3, t2
    TRAP_ARM 1f
    sy      s2, 48(a5)
1:  CHECK_NO_TRAP "S: sy without C, PTE.Y = 0"
    // The capability check comes first: cause 34, not 36.
    li      t2, PERM_W
    ypermc  a5, s3, t2
    TRAP_ARM 1f
    sy      s2, 48(a5)
1:  CHECK_TRAP "S: sy without W, PTE.Y = 0", CAUSE_CHERI_STORE
    TO_MMODE
    // Delegated to S.
    li      t2, 1 << CAUSE_CHERI_PTE_STORE
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_RR "medeleg holds bit 36", a3, t2
    LADDR   t2, s_handler
    csrw    CSR_STVEC, t2
    ENTER_LOWER MSTATUS_MPP_S, s_code2
s_code2:
    li      a5, -1
    LADDR   a7, 1f
    sy      s2, 16(s3)
1:  CHECK_EQ "S, delegated: scause", a5, CAUSE_CHERI_PTE_STORE
    yaddi   t4, s3, 16
    CHECK_RR "S, delegated: stval", a6, t4
    TO_MMODE
    csrw    CSR_MEDELEG, zero
    csrw    CSR_SATP, zero
    // M-mode is not translated: no fault.
    TRAP_ARM 1f
    sy      s2, 16(s3)
1:  CHECK_NO_TRAP "M: sy tagged, untranslated"
    j       done

    .balign 4
s_handler:
    csrr    a4, CSR_SEPC
    csrr    a5, CSR_SCAUSE
    csrr    a6, CSR_STVAL
    csrw    CSR_SEPC, a7
    sret
done:
    TEST_END
