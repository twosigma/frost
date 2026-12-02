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

// Cause 36 in integer pointer mode: under Sv39 a tagged capability stored by
// an integer-pointer-mode SY (authority ddc) through a page whose PTE lacks the
// capability bit faults with the virtual address; from S and from U.
#include "rvy_test.h"
#define PTE_S     0xcf                      /* V R W X A D, supervisor */
#define PTE_U     0xdf                      /* the same, user */
#define PTE_Y     (1 << 58)
#define VA_NOY    0x80100000                /* identity, PTE without Y */
#define VA_Y      0xc0100000                /* the same memory, PTE with Y */

    TEST_BEGIN "h_pte_int: cause 36 in integer pointer mode"
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrs    CSR_SENVCFG, t2
    // 1 GiB leaves, user pages (S reaches them with SUM): 0 and
    // 0x4000_0000 with Y, 0x8000_0000 identity without Y,
    // 0xc000_0000 -> 0x8000_0000 with Y.
    lla     s1, pt_root
    li      t2, PTE_U | PTE_Y
    sd      t2, 0(s1)
    li      t2, (0x40000 << 10) | PTE_U | PTE_Y
    sd      t2, 8(s1)
    li      t2, (0x80000 << 10) | PTE_U
    sd      t2, 16(s1)
    li      t2, (0x80000 << 10) | PTE_U | PTE_Y
    sd      t2, 24(s1)
    srli    t2, s1, 12
    li      t3, 8 << 60
    or      t2, t2, t3
    csrw    CSR_SATP, t2
    MKCAP   s2, DDR_SCRATCH, 0x100          // the capability stored
    yhir    t2, s2
    yhiw    a6, s2, t2                      // untagged copy
    li      s3, VA_NOY + 0x1000
    li      a7, VA_Y + 0x1000
    csrw    CSR_MEDELEG, zero
    // U-mode, integer pointer mode.
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    lla     t0, u_code
    csrw    CSR_MEPC, t0
    mret
u_code:
    TRAP_ARM 1f
    sy      s2, 0(a7)
1:  CHECK_NO_TRAP "U: sy tagged, PTE.Y = 1"
    ly      a3, 0(a7)
    yeq     s0, a3, s2
    CHECK_EQ "U: ly, PTE.Y = 1: tag kept", s0, 1
    TRAP_ARM 1f
    ly      a3, 0(s3)
1:  CHECK_NO_TRAP "U: ly, PTE.Y = 0"
    ytagr   s0, a3
    CHECK_EQ "U: ly, PTE.Y = 0: tag clear", s0, 0
    TRAP_ARM 1f
2:  sy      s2, 16(s3)
1:  CHECK_TRAP "U: sy tagged, PTE.Y = 0", CAUSE_CHERI_PTE_STORE
    addi    t4, s3, 16
    CHECK_TVAL_R "U: sy tagged, PTE.Y = 0", t4
    lla     t5, 2b
    CHECK_RR "U: sy tagged, PTE.Y = 0: mepc", s10, t5
    TRAP_ARM 1f
    sy      a6, 16(s3)
1:  CHECK_NO_TRAP "U: sy untagged, PTE.Y = 0"
    TRAP_ARM 1f
    amoswap.y a3, s2, (s3)
1:  CHECK_TRAP "U: amoswap.y tagged, PTE.Y = 0", CAUSE_CHERI_PTE_STORE
    CHECK_TVAL_R "U: amoswap.y tagged, PTE.Y = 0", s3
    // A ddc without C stores no tag: no fault. (ddc is U-writable.)
    csrr    t6, CSR_DDC
    li      t2, PERM_C
    ypermc  a5, t6, t2
    TRAP_ARM 1f
    csrw    CSR_DDC, a5
    sy      s2, 48(s3)
1:  csrw    CSR_DDC, t6
    CHECK_NO_TRAP "U: sy under a ddc without C, PTE.Y = 0"
    TO_MMODE
    // S-mode with SUM, integer pointer mode.
    li      t2, 1 << 18
    csrs    CSR_MSTATUS, t2
    // Supervisor code runs from supervisor pages: remap the first GiB.
    li      t2, PTE_S | PTE_Y
    sd      t2, 0(s1)
    // A TLB may still hold the user mapping.
    sfence.vma
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    TRAP_ARM 1f
    sy      s2, 16(s3)
1:  CHECK_TRAP "S: sy tagged, PTE.Y = 0", CAUSE_CHERI_PTE_STORE
    addi    t4, s3, 16
    CHECK_TVAL_R "S: sy tagged, PTE.Y = 0", t4
    TRAP_ARM 1f
    sy      s2, 16(a7)
1:  CHECK_NO_TRAP "S: sy tagged, PTE.Y = 1"
    TO_MMODE
    csrw    CSR_SATP, zero
    TEST_END

    .bss
    .balign 4096
pt_root: .zero 4096
