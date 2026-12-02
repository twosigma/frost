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

// A capability-width access to a device page is an access fault, with the
// virtual address, also when the translation comes from the data MMU's second
// 4 KiB cache after the page has left the DTLB. The scalar access that brings
// the page in, and one after the faults, work.
#include "rvy_test.h"
#define PTE_S     0xcf                      /* V R W X A D, supervisor */
#define PTE_Y     (1 << 58)
#define PTE_TABLE 1
#define VA_PAGES  0xc0000000                /* 4 KiB pages, by DDR_PT + 0x2000 */
#define DEV_PAGE  1                         /* the console's registers */
#define DDR_PAGE  32                        /* and 24 pages of DDR */
#define PAGES     24                        /* more than the DTLB has entries */

// Read one doubleword of every DDR page, so that the device page leaves the
// DTLB. Clobbers t2 to t4.
.macro FILL_DTLB
    PMV     t2, s4
    li      t3, PAGES
938: ld     zero, 0(t2)
    lui     t4, 1
    yadd    t2, t2, t4
    addi    t3, t3, -1
    bnez    t3, 938b
.endm

    TEST_BEGIN "devcap: capability access to a device page"
    PT_AT   s1
    PT_AT   s2, DDR_PT + 0x1000
    PT_AT   s3, DDR_PT + 0x2000
    li      t2, PTE_S | PTE_Y
    sd      t2, 0(s1)
    li      t2, (0x40000 << 10) | PTE_S | PTE_Y
    sd      t2, 8(s1)
    li      t2, (0x80000 << 10) | PTE_S | PTE_Y
    sd      t2, 16(s1)
    li      t2, ((DDR_PT + 0x1000) >> 2) | PTE_TABLE
    sd      t2, 24(s1)
    li      t2, ((DDR_PT + 0x2000) >> 2) | PTE_TABLE
    sd      t2, 0(s2)
    li      t2, (0x40000 << 10) | PTE_S | PTE_Y
    sd      t2, 8 * DEV_PAGE(s3)
    yaddi   t5, s3, 8 * DDR_PAGE
    li      t2, (DDR_SCRATCH >> 2) | PTE_S | PTE_Y
    li      t3, PAGES
1:  sd      t2, 0(t5)
    addi    t2, t2, 1 << 10
    yaddi   t5, t5, 8
    addi    t3, t3, -1
    bnez    t3, 1b
    srli    t2, s1, 12
    li      t3, 8 << 60
    or      t2, t2, t3
    csrw    CSR_SATP, t2

    CAPAT   s3, VA_PAGES + (DEV_PAGE << 12)
    CAPAT   s4, VA_PAGES + (DDR_PAGE << 12)
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    TRAP_ARM 1f
    lbu     a3, UART_TX_STATUS(s3)
1:  CHECK_NO_TRAP "scalar load, device page"
    FILL_DTLB
    li      a4, 0
    TRAP_ARM 1f
2:  ly      a3, 0x100(s3)
    li      a4, 1
1:  addi    a4, a4, 2
    CHECK_TRAP "ly, device page", CAUSE_LOAD_ACCESS
    CHECK_TVAL "ly, device page", VA_PAGES + (DEV_PAGE << 12) + 0x100
    LADDR   t5, 2b
    CHECK_RR "ly, device page: mepc", s10, t5
    CHECK_EQ "ly, device page: what follows runs once", a4, 2
    FILL_DTLB
    li      a4, 0
    TRAP_ARM 1f
2:  sy      s2, 0x100(s3)
    li      a4, 1
1:  addi    a4, a4, 2
    CHECK_TRAP "sy, device page", CAUSE_STORE_ACCESS
    CHECK_TVAL "sy, device page", VA_PAGES + (DEV_PAGE << 12) + 0x100
    LADDR   t5, 2b
    CHECK_RR "sy, device page: mepc", s10, t5
    CHECK_EQ "sy, device page: what follows runs once", a4, 2
    FILL_DTLB
    TRAP_ARM 1f
    lbu     a3, UART_TX_STATUS(s3)
1:  CHECK_NO_TRAP "scalar load after the faults"
    TO_MMODE
    TEST_END
