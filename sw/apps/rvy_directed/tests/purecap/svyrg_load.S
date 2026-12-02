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

// Svyrg capability load faults (YRGE = 1): cause 35 and the loaded tag.
//
// riscv-cheri f24621e3, src/cheri/cheri-pte-ext.adoc:
//   :80-83  YR = 0: YRG = 0 writes the loaded tag as 0, YRG = 1 is normal
//   :85-94, table :113-128  YR = 1 and YRG differing from sstatus.UYRG for a
//         user page (pte.u = 1) or sstatus.SYRG otherwise: CHERI Load Page
//         Fault (35); the generation is chosen by the page's U bit, not by
//         the privilege
//   :93, :96, :120-121  an implementation may trap conservatively, whatever
//         the loaded tag. FROST does, as the model does, so an
//         untagged capability in memory still gives 35
//   :70-74  only when the authority grants C; integer loads are never
//         capability loads
//   :89, :132  LR.Y and AMOSWAP.Y load capabilities too; a faulting AMO
//         writes nothing
// xtval = VA of the lowest byte (src/cheri/riscv-priv-integration.adoc:
// 305-312).
#include "rvy_test.h"
#include "svyrg.h"
#define FULL_S   (DATA_PPN | RW_S | YW | YD)
#define FULL_U   (DATA_PPN | RW_U | YW | YD)

    TEST_BEGIN "svyrg_load: cause 35 and the loaded tag"
    SVYRG_SETUP
    SET_MS  MS_YRGE
    PUT_TAGGED 0
    PUT_UNTAGGED 16

    // ---- S-mode, supervisor page, SYRG = 0 ----
    S_ACCESS FULL_S, ly a3, 0(s3)
    EXPECT_OK "S: ly, YR = 0, YRG = 0"
    ytagr   a4, a3
    CHECK_EQ "S: ly, YR = 0, YRG = 0: tag cleared", a4, 0
    yhir    a4, a3
    yhir    t2, s2
    CHECK_RR "S: ly, YR = 0, YRG = 0: bits kept", a4, t2
    S_ACCESS FULL_S | YRG, ly a3, 0(s3)
    EXPECT_OK "S: ly, YR = 0, YRG = 1"
    yeq     a4, a3, s2
    CHECK_EQ "S: ly, YR = 0, YRG = 1: tag kept", a4, 1
    S_ACCESS FULL_S | YR, ly a3, 0(s3)
    EXPECT_OK "S: ly, YR = 1, YRG = SYRG = 0"
    yeq     a4, a3, s2
    CHECK_EQ "S: ly, YR = 1, YRG = SYRG: tag kept", a4, 1
    li      a3, 0x77
    S_ACCESS FULL_S | YR | YRG, ly a3, 0(s3)
    EXPECT_TRAP_AT "S: ly tagged, YR = 1, YRG = 1, SYRG = 0", CAUSE_CHERI_PTE_LOAD, VA_T
    CHECK_EQ "S: ly faulting: rd unchanged", a3, 0x77
    // Conservative: the capability in memory has no tag, still 35.
    S_ACCESS FULL_S | YR | YRG, ly a3, 16(s3)
    EXPECT_TRAP_AT "S: ly untagged, YRG stale (conservative)", CAUSE_CHERI_PTE_LOAD, VA_T + 16
    // Integer loads and an authority without C: no fault.
    S_ACCESS FULL_S | YR | YRG, ld a3, 0(s3)
    EXPECT_OK "S: ld, YRG stale"
    li      t2, PERM_C
    ypermc  s3, s3, t2
    S_ACCESS FULL_S | YR | YRG, ly a3, 0(s3)
    EXPECT_OK "S: ly, authority without C, YRG stale"
    ytagr   a4, a3
    CHECK_EQ "S: ly, authority without C: tag cleared", a4, 0
    CAPAT   s3, VA_T
    // LR.Y and AMOSWAP.Y.
    S_ACCESS FULL_S | YR | YRG, lr.y a3, (s3)
    EXPECT_TRAP_AT "S: lr.y, YRG stale", CAUSE_CHERI_PTE_LOAD, VA_T
    S_ACCESS FULL_S | YR | YRG, amoswap.y a3, s4, (s3)
    EXPECT_TRAP_AT "S: amoswap.y untagged value, YRG stale", CAUSE_CHERI_PTE_LOAD, VA_T
    TAG_AT  a3, 0
    CHECK_EQ "S: amoswap.y faulting: memory unchanged", a3, 1
    S_ACCESS FULL_S, amoswap.y a3, s4, (s3)
    EXPECT_OK "S: amoswap.y, YR = 0, YRG = 0"
    ytagr   a4, a3
    CHECK_EQ "S: amoswap.y, YR = 0, YRG = 0: loaded tag cleared", a4, 0
    PUT_TAGGED 0
    // SYRG = 1: the generations swap roles.
    SET_MS  MS_SYRG
    S_ACCESS FULL_S | YR | YRG, ly a3, 0(s3)
    EXPECT_OK "S: ly, YR = 1, YRG = SYRG = 1"
    yeq     a4, a3, s2
    CHECK_EQ "S: ly, YRG = SYRG = 1: tag kept", a4, 1
    S_ACCESS FULL_S | YR, ly a3, 0(s3)
    EXPECT_TRAP "S: ly, YR = 1, YRG = 0, SYRG = 1", CAUSE_CHERI_PTE_LOAD, VA_T

    // ---- User pages compare with UYRG (SYRG = 1, UYRG = 0) ----
    U_ACCESS FULL_U | YR | YRG, ly a3, 0(s3)
    EXPECT_TRAP_AT "U: ly, YRG = 1, UYRG = 0 (SYRG = 1)", CAUSE_CHERI_PTE_LOAD, VA_T
    U_ACCESS FULL_U | YR, ly a3, 0(s3)
    EXPECT_OK "U: ly, YRG = UYRG = 0"
    yeq     a4, a3, s2
    CHECK_EQ "U: ly, YRG = UYRG: tag kept", a4, 1
    U_ACCESS FULL_U, ly a3, 0(s3)
    EXPECT_OK "U: ly, YR = 0, YRG = 0"
    ytagr   a4, a3
    CHECK_EQ "U: ly, YR = 0, YRG = 0: tag cleared", a4, 0
    // S-mode reading a user page (SUM): still UYRG, not the privilege's SYRG.
    SET_MS  MS_SUM
    S_ACCESS FULL_U | YR, ly a3, 0(s3)
    EXPECT_OK "S, SUM: user page, YRG = UYRG = 0 (SYRG = 1)"
    S_ACCESS FULL_U | YR | YRG, ly a3, 0(s3)
    EXPECT_TRAP "S, SUM: user page, YRG = 1, UYRG = 0 (SYRG = 1)", CAUSE_CHERI_PTE_LOAD, VA_T
    CLR_MS  MS_SUM
    SET_MS  MS_UYRG
    U_ACCESS FULL_U | YR | YRG, ly a3, 0(s3)
    EXPECT_OK "U: ly, YRG = UYRG = 1"
    U_ACCESS FULL_U | YR, ly a3, 0(s3)
    EXPECT_TRAP "U: ly, YRG = 0, UYRG = 1", CAUSE_CHERI_PTE_LOAD, VA_T

    // ---- M-mode with MPRV and MPP = U: the user page's UYRG (= 1) ----
    li      t2, FULL_U | YR
    sd      t2, SLOT_OFF(s1)
    sfence.vma zero, zero
    li      t2, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t2
    TRAP_ARM 1f
    li      t2, MS_MPRV
    csrs    CSR_MSTATUS, t2
2:  ly      a3, 0(s3)
1:  li      t2, MS_MPRV
    csrc    CSR_MSTATUS, t2
    CHECK_TRAP "M, MPRV, MPP = U: ly, YRG = 0, UYRG = 1", CAUSE_CHERI_PTE_LOAD
    CHECK_TVAL "M, MPRV, MPP = U: ly", VA_T

    // ---- Delegated to S ----
    CLR_MS  MS_SYRG | MS_UYRG
    li      t2, 1 << CAUSE_CHERI_PTE_LOAD
    csrw    CSR_MEDELEG, t2
    LADDR   t2, s_handler
    csrw    CSR_STVEC, t2
    li      t2, FULL_S | YR | YRG
    sd      t2, SLOT_OFF(s1)
    li      t2, CODE_S
    sd      t2, 0(s1)
    sfence.vma zero, zero
    li      a4, -1
    LADDR   t4, 2f
    ENTER_LOWER MSTATUS_MPP_S, 1f
1:  ly      a3, 48(s3)
2:  TO_MMODE
    csrw    CSR_MEDELEG, zero
    CHECK_EQ "S, delegated: scause", a4, CAUSE_CHERI_PTE_LOAD
    CHECK_EQ "S, delegated: stval", t5, VA_T + 48
    csrw    CSR_SATP, zero
    j       done

    // S-mode handler: a4 = scause, t5 = stval, resume at t4.
    .balign 4
s_handler:
    csrr    a4, CSR_SCAUSE
    csrr    t5, CSR_STVAL
    csrw    CSR_SEPC, t4
    sret
done:
    TEST_END
