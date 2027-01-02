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

// CHERI traps in M, S and U, including delegated faults. Check the saved
// capability, sepc address updates and fault priority during translation.
#include "rvy_test.h"
#include "svyrg.h"

    TEST_BEGIN "traps: capability faults, sepc and page checks in M, S and U"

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

// Both sums end in one. JALR clears that bit in the target address,
// but must check the original sentry address and immediate separately.
.macro SENTRY_LOW_BIT name, delta, offset
    yaddi   a3, s1, \delta
    yseale  a3, a3
    ytagr   t2, a3
    CHECK_EQ "\name: source tag", t2, 1
    TRAP_ARM 800f
    jalr    zero, \offset(a3)
800: CHECK_TRAP "\name", CAUSE_CHERI_FETCH
    CHECK_TVAL "\name", 0
    CHECK_RR "\name: mepc", s10, s1
    ytagr   t2, s10
    CHECK_EQ "\name: mepc tag", t2, 0
.endm

// A sentry at 0x1002 distinguishes a suppressed write from an address
// update that leaves every address bit unchanged. Each instruction must
// return the full old capability in a3.
.macro SEPC_CASE name, tag, address, insn:vararg
    csrw    CSR_SEPC, s1
    li      t2, 0
    \insn
    csrr    a4, CSR_SEPC
    yeq     t3, a3, s1
    CHECK_EQ "\name: old sentry", t3, 1
    ytagr   t3, a4
    CHECK_EQ "\name: tag", t3, \tag
    CHECK_EQ "\name: address", a4, \address
.endm

// A 16-byte access at offset 8 overlaps both slots. Compare each entire
// capability, including its tag, before issuing the next faulting access.
.macro CHECK_PAIR name
    ly      a3, 0(s0)
    yeq     t2, a3, gp
    CHECK_EQ "\name: first capability unchanged", t2, 1
    ly      a3, 16(s0)
    yeq     t2, a3, s0
    CHECK_EQ "\name: second capability unchanged", t2, 1
.endm

done:
    LADDR   s1, landing
    SENTRY_LOW_BIT "odd sentry", 1, 0
    SENTRY_LOW_BIT "sentry plus one", 0, 1

    CAPAT   s1, 0x1002
    yseale  s1, s1
    SEPC_CASE "csrrs x0", 1, 0x1002, csrrs a3, CSR_SEPC, zero
    SEPC_CASE "csrrc x0", 1, 0x1002, csrrc a3, CSR_SEPC, zero
    SEPC_CASE "csrrs t2=0", 0, 0x1002, csrrs a3, CSR_SEPC, t2
    SEPC_CASE "csrrc t2=0", 0, 0x1002, csrrc a3, CSR_SEPC, t2
    SEPC_CASE "csrrsi 0", 1, 0x1002, csrrsi a3, CSR_SEPC, 0
    SEPC_CASE "csrrci 0", 1, 0x1002, csrrci a3, CSR_SEPC, 0
    SEPC_CASE "csrrsi 4", 0, 0x1006, csrrsi a3, CSR_SEPC, 4
    SEPC_CASE "csrrci 2", 0, 0x1000, csrrci a3, CSR_SEPC, 2
    SEPC_CASE "csrrwi 2", 0, 2, csrrwi a3, CSR_SEPC, 2

    // Misaligned capability accesses fault before translation. Each aligned
    // control takes the fault that the same page would otherwise raise.
    SVYRG_SETUP
    SET_MS  MS_YRGE
    ybndswi s3, s3, 32
    S_ACCESS 0, ly a3, 0(s3)
    EXPECT_TRAP_AT "aligned ly, unmapped", CAUSE_LOAD_PF, VA_T
    ymv     a3, s2
    S_ACCESS 0, ly a3, 8(s3)
    EXPECT_TRAP_AT "misaligned ly, unmapped", CAUSE_LOAD_ACCESS, VA_T + 8
    yeq     t2, a3, s2
    CHECK_EQ "faulting ly preserves destination", t2, 1

    sy      gp, 0(s0)
    sy      s0, 16(s0)
    S_ACCESS DATA_PPN | RW_S | YD, sy s2, 0(s3)
    EXPECT_TRAP_AT "aligned sy, YW clear", CAUSE_CHERI_PTE_STORE, VA_T
    S_ACCESS DATA_PPN | RW_S | YD, sy s2, 8(s3)
    EXPECT_TRAP_AT "misaligned sy, YW clear", CAUSE_STORE_ACCESS, VA_T + 8
    CHECK_PAIR "misaligned sy"

    yaddi   a4, s3, 8
    S_ACCESS DATA_PPN | RW_S | YD, sc.y a3, s2, (a4)
    EXPECT_TRAP_AT "misaligned sc.y, YW clear", CAUSE_STORE_ACCESS, VA_T + 8
    CHECK_PAIR "misaligned sc.y"
    S_ACCESS DATA_PPN | RW_S | YD, amoswap.y a3, s2, (a4)
    EXPECT_TRAP_AT "misaligned amoswap.y, YW clear", CAUSE_STORE_ACCESS, VA_T + 8
    CHECK_PAIR "misaligned amoswap.y"

    // Without C the stored payload survives with its tag cleared. Only a
    // store that would leave a set tag needs YD on this page.
    li      t2, PERM_C
    ypermc  a4, s3, t2
    S_ACCESS DATA_PPN | RW_S | YW, sy s2, 16(a4)
    EXPECT_OK "sy without C, YD clear"
    ly      a3, 16(s0)
    yeq     t2, a3, s4
    CHECK_EQ "sy without C: untagged data", t2, 1

    // Populate the translation once. SYRG selects the generation on each
    // supervisor-page access, including a repeat without SFENCE.VMA.
    li      t2, DATA_PPN | RW_S | YR | YW | YD
    sd      t2, SLOT_OFF(s1)
    sfence.vma zero, zero
    ENTER_LOWER MSTATUS_MPP_S, 810f
810: TRAP_ARM 811f
    ly      a4, 0(s3)
811: mv     t4, s8
    ymv     a3, s2
    li      t2, MS_SYRG
    TRAP_ARM 813f
    csrs    CSR_SSTATUS, t2
812: ly     a3, 0(s3)
813: mv     a6, s8
    mv      a7, s9
    LADDR   t3, 812b
    sub     a5, s10, t3
    TO_MMODE
    CHECK_EQ "ly before SYRG change: cause", t4, -1
    yeq     t2, a4, gp
    CHECK_EQ "ly before SYRG change: data", t2, 1
    EXPECT_TRAP_AT "ly after SYRG change", CAUSE_CHERI_PTE_LOAD, VA_T
    yeq     t2, a3, s2
    CHECK_EQ "generation fault preserves destination", t2, 1

    csrw    CSR_SATP, zero
    CLR_MS  MS_YRGE | MS_SYRG
    CHECK_EQ "traps in M", s11, 32
    TEST_END
