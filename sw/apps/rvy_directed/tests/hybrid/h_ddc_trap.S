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

// Traps do not touch ddc: a handler entered in integer pointer mode runs under
// the ddc of the interrupted code. A handler whose own accesses fall outside it
// faults; one that swaps ddc first (the software convention) does not.
#include "rvy_test.h"
    TEST_BEGIN "h_ddc_trap: ddc across trap entry and return"

    MKCAP   s1, DDR_SCRATCH, 0x100          // narrow ddc for the "user" code
    li      s2, DDR_SCRATCH
    csrr    s3, CSR_MTVEC

    // 1. ddc is the same value before, inside and after a trap.
    lla     t2, h_read
    csrw    CSR_MTVEC, t2
    csrw    CSR_DDC, s1
    INSN32(0)                               // trap; the handler copies ddc to a5
    csrr    a6, CSR_DDC
    csrw    CSR_DDC, gp
    yeq     s0, a5, s1
    CHECK_EQ "the handler sees the interrupted code's ddc", s0, 1
    yeq     s0, a6, s1
    CHECK_EQ "ddc after the return is unchanged", s0, 1

    // 2. A handler that loads from its own data under the narrow ddc faults
    //    inside the handler (a nested trap: cause 33, mepc in the handler).
    lla     t2, h_naive
    csrw    CSR_MTVEC, t2
    li      a7, 0
    csrw    CSR_DDC, s1
    INSN32(0)
    csrw    CSR_DDC, gp
    CHECK_EQ "naive handler: nested trap cause", a4, CAUSE_CHERI_LOAD
    lla     t3, h_naive_load
    CHECK_RR "naive handler: nested mepc is the handler's load", a5, t3
    lla     t3, hdata
    CHECK_RR "naive handler: nested mtval is the handler's data", a6, t3

    // 3. A handler that swaps ddc with a saved root (kept in mtidc here, an
    //    RVY CSR that is YLEN in integer pointer mode) can use its data.
    csrw    CSR_MTIDC, gp
    lla     t2, h_swap
    csrw    CSR_MTVEC, t2
    lla     t3, hdata
    li      t2, 0x5151
    sd      t2, 0(t3)
    li      a7, 0
    csrw    CSR_DDC, s1
    INSN32(0)
    csrr    a6, CSR_DDC
    csrw    CSR_DDC, gp
    CHECK_EQ "swapping handler: read its data", a7, 0x5151
    yeq     s0, a6, s1
    CHECK_EQ "swapping handler: ddc restored for the interrupted code", s0, 1
    csrw    CSR_MTVEC, s3
    j       done

    .balign 4
h_read:
    csrr    a5, CSR_DDC
    csrr    s10, CSR_MEPC
    addi    s10, s10, 4
    csrw    CSR_MEPC, s10
    mret

    // First entry: the illegal instruction. The load below then faults and
    // re-enters with cause 33; that entry records and skips past the load.
    .balign 4
h_naive:
    csrr    a4, CSR_MCAUSE
    li      s5, CAUSE_CHERI_LOAD
    beq     a4, s5, 1f
    csrr    s10, CSR_MEPC                   // of the illegal instruction
    lla     s5, hdata
h_naive_load:
    ld      a7, 0(s5)
    addi    s10, s10, 4
    csrw    CSR_MEPC, s10
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    mret
1:  csrr    a5, CSR_MEPC
    csrr    a6, CSR_MTVAL
    addi    a5, a5, 4
    csrw    CSR_MEPC, a5
    addi    a5, a5, -4
    mret

    .balign 4
h_swap:
    csrrw   s5, CSR_MTIDC, s5               // s5 = saved root, mtidc = old s5
    csrrw   s5, CSR_DDC, s5                 // ddc = root, s5 = interrupted ddc
    lla     s10, hdata
    ld      a7, 0(s10)
    csrr    s10, CSR_MEPC
    addi    s10, s10, 4
    csrw    CSR_MEPC, s10
    csrrw   s5, CSR_DDC, s5                 // ddc = interrupted, s5 = root
    csrrw   s5, CSR_MTIDC, s5               // mtidc = root again
    mret
done:
    TEST_END
    .bss
    .balign 16
hdata: .zero 16
