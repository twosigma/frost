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

// CHERI fault causes: 32 (instruction, xtval 0), 33 (load) and 34 (store)
// with xtval = the address, in M, S and U mode, undelegated and delegated,
// and what xepc holds.
#include "rvy_test.h"

    TEST_BEGIN "traps: causes 32, 33, 34 in M, S and U"

    // ---- cause 32: instruction fetch through a bad PCC ----
    // Untagged target.
    LADDR   s1, landing
    yhir    t2, s1
    yhiw    a3, s1, t2
    TRAP_ARM 1f
    jr      a3
1:  CHECK_TRAP "jump to an untagged capability", CAUSE_CHERI_FETCH
    CHECK_TVAL "jump to an untagged capability", 0
    CHECK_RR "mepc is the target", s10, s1
    ytagr   s0, s10
    CHECK_EQ "mepc has no tag", s0, 0
    // No execute permission.
    li      t2, PERM_X
    ypermc  a3, s1, t2
    TRAP_ARM 1f
    jr      a3
1:  CHECK_TRAP "jump to a capability without X", CAUSE_CHERI_FETCH
    CHECK_TVAL "jump to a capability without X", 0
    CHECK_RR "without X: mepc is the target", s10, s1
    ytagr   s0, s10
    CHECK_EQ "without X: mepc keeps its tag", s0, 1
    ypermr  s0, s10
    CHECK_EQ "without X: mepc has the target's permissions", s0, PERM_ROOT & ~(PERM_X | PERM_ASR)
    // A sentry entered with an offset is not unsealed.
    yaddi   a3, s1, -4
    yseale  a3, a3
    TRAP_ARM 1f
    jalr    zero, 4(a3)
1:  CHECK_TRAP "sentry with an offset", CAUSE_CHERI_FETCH
    CHECK_TVAL "sentry with an offset", 0
    CHECK_RR "sentry with an offset: mepc is the target", s10, s1
    ytagr   s0, s10
    CHECK_EQ "sentry with an offset: mepc has no tag", s0, 0
    // Running off the end of PCC: one instruction in bounds.
    ybndswi a3, s1, 4
    TRAP_ARM 1f
    jr      a3
1:  CHECK_TRAP "fall off the end of PCC", CAUSE_CHERI_FETCH
    CHECK_TVAL "fall off the end of PCC", 0
    yaddi   t3, s1, 4
    CHECK_RR "fall off the end: mepc is the first address outside", s10, t3
    ytagr   s0, s10
    CHECK_EQ "fall off the end: mepc tagged", s0, 1
    ylenr   s0, s10
    CHECK_EQ "fall off the end: mepc has the bounds of PCC", s0, 4
    CHECK_EQ "the instruction in bounds ran", a4, 0x77
    // A 4-byte instruction whose second half is out of bounds.
    ybndswi a3, s1, 6
    li      a4, 0
    TRAP_ARM 1f
    jr      a3
1:  CHECK_TRAP "instruction straddles the end of PCC", CAUSE_CHERI_FETCH
    CHECK_TVAL "instruction straddles the end of PCC", 0
    CHECK_RR "straddle: mepc is the instruction", s10, t3
    // A jump that leaves the bounds of PCC.
    LADDR   a3, jumper
    ybndswi a3, a3, 8
    TRAP_ARM 1f
    jr      a3
1:  CHECK_TRAP "jal out of PCC bounds", CAUSE_CHERI_FETCH
    CHECK_TVAL "jal out of PCC bounds", 0
    CHECK_RR "jal out of bounds: mepc is the target", s10, s1
    // Target address outside the representable range: the tag is lost.
    ybndswi a3, s1, 8
    li      t2, 0x2ffc
    yadd    a3, a3, t2
    TRAP_ARM 1f
    jalr    zero, 8(a3)
1:  CHECK_TRAP "jalr to an unrepresentable address", CAUSE_CHERI_FETCH
    ytagr   s0, s10
    CHECK_EQ "unrepresentable target: mepc has no tag", s0, 0

    // ---- causes 33 and 34 in M-mode ----
    MKCAP   s2, DDR_SCRATCH, 0x40
    yaddi   s3, s2, 0x40
    TRAP_ARM 1f
2:  ld      a3, 0x40(s2)
1:  CHECK_TRAP "M load", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "M load", s3
    LADDR   t3, 2b
    CHECK_RR "M load: mepc", s10, t3
    ytagr   s0, s10
    CHECK_EQ "M load: mepc tagged", s0, 1
    ytyper  s0, s10
    CHECK_EQ "M load: mepc unsealed", s0, 0
    TRAP_ARM 1f
    sd      a3, 0x40(s2)
1:  CHECK_TRAP "M store", CAUSE_CHERI_STORE
    CHECK_TVAL_R "M store", s3

    // ---- S-mode, not delegated: taken in M ----
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    TRAP_ARM 1f
    ld      a3, 0x40(s2)
1:  CHECK_TRAP "S load, not delegated", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "S load, not delegated", s3
    TRAP_ARM 1f
    sy      s2, 0x40(s2)
1:  CHECK_TRAP "S store, not delegated", CAUSE_CHERI_STORE
    CHECK_TVAL_R "S store, not delegated", s3
    TO_MMODE
    CHECK_EQ "back from S", s8, CAUSE_ECALL_S

    // ---- S-mode and U-mode, delegated: taken in S ----
    li      t2, (1 << CAUSE_CHERI_FETCH) | (1 << CAUSE_CHERI_LOAD) | (1 << CAUSE_CHERI_STORE)
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_RR "medeleg holds bits 32 to 34", a3, t2
    LADDR   t2, s_handler
    csrw    CSR_STVEC, t2
    ENTER_LOWER MSTATUS_MPP_S, s_code2
s_code2:
    li      a5, -1
    LADDR   a7, 1f
2:  ld      a3, 0x40(s2)
1:  CHECK_EQ "S load, delegated: scause", a5, CAUSE_CHERI_LOAD
    CHECK_RR "S load, delegated: stval", a6, s3
    LADDR   t3, 2b
    CHECK_RR "S load, delegated: sepc", a4, t3
    ytagr   s0, a4
    CHECK_EQ "S load, delegated: sepc tagged", s0, 1
    yeq     s0, a4, t3
    CHECK_EQ "S load, delegated: sepc equals faulting pc", s0, 1
    li      a5, -1
    LADDR   a7, 1f
    sb      zero, 0x40(s2)
1:  CHECK_EQ "S store, delegated: scause", a5, CAUSE_CHERI_STORE
    CHECK_RR "S store, delegated: stval", a6, s3
    li      a5, -1
    LADDR   a7, 1f
    li      t2, PERM_X
    ypermc  a3, s1, t2
    jr      a3
1:  CHECK_EQ "S fetch, delegated: scause", a5, CAUSE_CHERI_FETCH
    CHECK_EQ "S fetch, delegated: stval", a6, 0
    CHECK_RR "S fetch, delegated: sepc", a4, s1
    // To U-mode, with the S handler still installed.
    LADDR   t2, u_code
    csrw    CSR_SEPC, t2
    li      t2, 1 << 8
    csrc    CSR_SSTATUS, t2
    sret
u_code:
    li      a5, -1
    LADDR   a7, 1f
    ld      a3, 0x40(s2)
1:  CHECK_EQ "U load, delegated: scause", a5, CAUSE_CHERI_LOAD
    CHECK_RR "U load, delegated: stval", a6, s3
    li      a5, -1
    LADDR   a7, 1f
    sy      s2, 0x40(s2)
1:  CHECK_EQ "U store, delegated: scause", a5, CAUSE_CHERI_STORE
    CHECK_RR "U store, delegated: stval", a6, s3
    TO_MMODE
    CHECK_EQ "back from U", s8, CAUSE_ECALL_U
    csrw    CSR_MEDELEG, zero
    // U-mode, not delegated.
    ENTER_LOWER 0, u_code2
u_code2:
    TRAP_ARM 1f
    lw      a3, 0x40(s2)
1:  CHECK_TRAP "U load, not delegated", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "U load, not delegated", s3
    TO_MMODE
    CHECK_EQ "traps in M", s11, 15
    j       done

    // Targets of the fetch cases.
    .balign 4
landing:
    li      a4, 0x77
    li      a4, 0x78
    j       fetch_escape
jumper:
    nop
    j       landing
fetch_escape:
    // Reached only if a fetch case did not trap.
    li      s8, -2
    jr      s7

    // S-mode handler: a4 = sepc, a5 = scause, a6 = stval; resumes at a7.
    .balign 4
s_handler:
    csrr    a4, CSR_SEPC
    csrr    a5, CSR_SCAUSE
    csrr    a6, CSR_STVAL
    csrw    CSR_SEPC, a7
    sret
done:
    TEST_END
