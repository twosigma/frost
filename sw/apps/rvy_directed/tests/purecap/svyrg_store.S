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

// Svyrg capability dirty tracking (YRGE = 1, Svade): cause 36.
//
// riscv-cheri f24621e3, src/cheri/cheri-pte-ext.adoc:
//   :138  YW = 0: a capability store or AMO whose to-be-stored capability is
//         valid raises the CHERI Store/AMO Page Fault (36)
//   :145-154, table :159-172  YW = 1, YD = 0, to-be-stored tag 1: 36 under
//         Svade (FROST and the model have no hardware A/D update); YW = 1,
//         YD = 1: normal; to-be-stored tag 0: normal in every row
//   :70-74  only when the authority grants C (a store without C stores no
//         tag: src/cheri/insns/store_32bit_cap.adoc:26-35, also SL with a
//         local value)
//   :174-178  SC.Y triggers dirty tracking for a valid cs2 even if the store
//         fails; FROST takes 36 then too
//   :80-83 with :132  AMOSWAP.Y: the load half follows YR/YRG, the store
//         half YW/YD; with YR = 0, YRG = 0 the loaded tag is cleared and the
//         stored tag is kept
// xtval = VA of the lowest byte (src/cheri/riscv-priv-integration.adoc:305-312).
#include "rvy_test.h"
#include "svyrg.h"

    TEST_BEGIN "svyrg_store: cause 36, capability dirty tracking"
    SVYRG_SETUP
    MKCAP   t6, DDR_SCRATCH2, 0x40          // a second capability (no macro
                                            // touches t6)
    SET_MS  MS_YRGE

    // ---- S-mode, supervisor page ----
    PUT_UNTAGGED 16
    S_ACCESS DATA_PPN | RW_S | YR | YRG, sy s2, 16(s3)
    EXPECT_TRAP_AT "S: sy tagged, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    TAG_AT  a3, 16
    CHECK_EQ "S: sy tagged, YW = 0: memory unchanged", a3, 0
    S_ACCESS DATA_PPN | RW_S | YR | YRG, sy s4, 16(s3)
    EXPECT_OK "S: sy untagged, YW = 0"
    S_ACCESS DATA_PPN | RW_S | YR | YRG, sd zero, 32(s3)
    EXPECT_OK "S: sd, YW = 0"
    S_ACCESS DATA_PPN | RW_S | YR | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP_AT "S: sy tagged, YW = 1, YD = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS DATA_PPN | RW_S | YR | YRG | YW, sy s4, 16(s3)
    EXPECT_OK "S: sy untagged, YW = 1, YD = 0"
    S_ACCESS DATA_PPN | RW_S | YR | YRG | YD, sy s2, 16(s3)
    EXPECT_TRAP "S: sy tagged, YW = 0, YD = 1", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS DATA_PPN | RW_S | YRG | YW | YD, sy s2, 16(s3)
    EXPECT_OK "S: sy tagged, YW = 1, YD = 1"
    TAG_AT  a3, 16
    CHECK_EQ "S: sy tagged, YW = 1, YD = 1: tag stored", a3, 1
    // No C in the authority: the stored tag is 0, so no fault.
    li      t2, PERM_C
    ypermc  s3, s3, t2
    S_ACCESS DATA_PPN | RW_S | YRG, sy s2, 48(s3)
    EXPECT_OK "S: sy tagged, authority without C, YW = 0"
    CAPAT   s3, VA_T
    // No SL in the authority and a local (no G) value: stored tag 0.
    li      t2, PERM_SL
    ypermc  s3, s3, t2
    li      t2, PERM_G
    ypermc  a4, s2, t2
    S_ACCESS DATA_PPN | RW_S | YRG, sy a4, 48(s3)
    EXPECT_OK "S: sy local, authority without SL, YW = 0"
    S_ACCESS DATA_PPN | RW_S | YRG, sy s2, 48(s3)
    EXPECT_TRAP "S: sy global, authority without SL, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T + 48
    CAPAT   s3, VA_T

    // ---- SC.Y ----
    // With a reservation: 36 at translation.
    S_ACCESS_PRE DATA_PPN | RW_S | YRG | YW, LRY_S3, sc.y a3, s2, (s3)
    EXPECT_TRAP_AT "S: lr.y; sc.y tagged, YW = 1, YD = 0", CAUSE_CHERI_PTE_STORE, VA_T
    // Without one (an SC clears it): still 36 (spec :177).
    CAPAT   t2, DDR_SCRATCH2 + 0x80
    sc.d    t3, zero, (t2)
    li      a3, 0x55
    S_ACCESS DATA_PPN | RW_S | YRG | YW, sc.y a3, s2, (s3)
    EXPECT_TRAP_AT "S: sc.y tagged, lost reservation, YW = 1, YD = 0", CAUSE_CHERI_PTE_STORE, VA_T
    CHECK_EQ "S: sc.y faulting: rd unchanged", a3, 0x55
    S_ACCESS DATA_PPN | RW_S | YRG, sc.y a3, s2, (s3)
    EXPECT_TRAP "S: sc.y tagged, lost reservation, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T
    S_ACCESS DATA_PPN | RW_S | YRG | YW, sc.y a3, s4, (s3)
    EXPECT_OK "S: sc.y untagged, lost reservation, YW = 1, YD = 0"
    CHECK_EQ "S: sc.y untagged, lost reservation: fails", a3, 1

    // ---- AMOSWAP.Y ----
    // YR = 0, YRG = 0, YW = YD = 1: no fault; the old value comes back
    // untagged, the new one is stored with its tag.
    PUT_TAGGED 0
    S_ACCESS DATA_PPN | RW_S | YW | YD, amoswap.y a3, t6, (s3)
    EXPECT_OK "S: amoswap.y, YR = 0, YRG = 0, YW = YD = 1"
    ytagr   a4, a3
    CHECK_EQ "S: amoswap.y: loaded tag cleared", a4, 0
    yhir    a4, a3
    yhir    t2, s2
    CHECK_RR "S: amoswap.y: loaded bits kept", a4, t2
    ly      a3, 0(s0)
    yeq     a4, a3, t6
    CHECK_EQ "S: amoswap.y: stored capability with its tag", a4, 1
    // Stored half faults: YW = 0, and YW = 1 with YD = 0.
    PUT_UNTAGGED 0
    S_ACCESS DATA_PPN | RW_S | YRG, amoswap.y a3, s2, (s3)
    EXPECT_TRAP_AT "S: amoswap.y tagged, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T
    TAG_AT  a3, 0
    CHECK_EQ "S: amoswap.y faulting: memory unchanged", a3, 0
    S_ACCESS DATA_PPN | RW_S | YRG | YW, amoswap.y a3, s2, (s3)
    EXPECT_TRAP "S: amoswap.y tagged, YW = 1, YD = 0", CAUSE_CHERI_PTE_STORE, VA_T
    S_ACCESS DATA_PPN | RW_S | YRG, amoswap.y a3, s4, (s3)
    EXPECT_OK "S: amoswap.y untagged, YW = 0"
    // Both halves would fault (YW = 0 and a stale generation): 36 (:132).
    PUT_TAGGED 0
    S_ACCESS DATA_PPN | RW_S | YR | YRG, amoswap.y a3, s2, (s3)
    EXPECT_TRAP "S: amoswap.y tagged, YW = 0 and YRG stale", CAUSE_CHERI_PTE_STORE, VA_T

    // ---- U-mode, user page ----
    U_ACCESS DATA_PPN | RW_U | YRG, sy s2, 16(s3)
    EXPECT_TRAP_AT "U: sy tagged, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    U_ACCESS DATA_PPN | RW_U | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP_AT "U: sy tagged, YW = 1, YD = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    U_ACCESS DATA_PPN | RW_U | YRG | YW, sy s4, 16(s3)
    EXPECT_OK "U: sy untagged, YW = 1, YD = 0"
    U_ACCESS DATA_PPN | RW_U | YRG | YW | YD, sy s2, 16(s3)
    EXPECT_OK "U: sy tagged, YW = 1, YD = 1"

    // ---- Delegated to S ----
    li      t2, 1 << CAUSE_CHERI_PTE_STORE
    csrw    CSR_MEDELEG, t2
    LADDR   t2, s_handler
    csrw    CSR_STVEC, t2
    li      a6, -1
    li      a7, -1
    li      t2, DATA_PPN | RW_S | YRG | YW
    sd      t2, SLOT_OFF(s1)
    li      t2, CODE_S
    sd      t2, 0(s1)
    sfence.vma zero, zero
    LADDR   t4, 2f
    ENTER_LOWER MSTATUS_MPP_S, 1f
1:  sy      s2, 32(s3)
2:  TO_MMODE
    csrw    CSR_MEDELEG, zero
    CHECK_EQ "S, delegated: scause", a4, CAUSE_CHERI_PTE_STORE
    CHECK_EQ "S, delegated: stval", t5, VA_T + 32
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
