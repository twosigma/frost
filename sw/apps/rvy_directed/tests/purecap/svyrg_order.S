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

// Svyrg (YRGE = 1) fault order against page faults and other faults.
//
// riscv-cheri f24621e3, translation process of src/cheri/cheri-pte-ext.adoc
// (Svade; FROST and the model never update A/D in hardware):
//   :226  step 6, pte.u against the privilege, SUM, MXR -> page fault
//   :228  step 7, a capability store with tag 1 not allowed by pte.rvy
//         (YW = 0) -> CHERI Store/AMO Page Fault (36), including device pages
//   :232  step 9, R/W/X -> page fault
//   :234-238  step 10, A = 0, or a store with D = 0, or a tagged capability
//         store with YD = 0: under Svade, 36 if it is a tagged capability
//         store with YD = 0, otherwise a page fault. FROST follows this; the
//         model needs a fix for it (without one it gives 15 when A = 0 or
//         D = 0)
//   :255-257  NOTE: 36 before W and before A/D so that one trap serves both
// Cause 35 is the lowest priority (src/cheri/riscv-priv-integration.adoc:
// 287-301, src/cheri/cheri-pte-ext.adoc:98-99): any page fault, a capability
// misalignment, a physical access fault on local RAM and a CHERI
// check on the authority (33) all come first. FROST raises 35 conservatively
// at translation, after every other check.
#include "rvy_test.h"
#include "svyrg.h"
#define NO_A     (DATA_PPN | PTE_V | PTE_R | PTE_W | PTE_D)
#define NO_D     (DATA_PPN | PTE_V | PTE_R | PTE_W | PTE_A)
#define NO_AD    (DATA_PPN | PTE_V | PTE_R | PTE_W)
#define RO_S     (DATA_PPN | PTE_V | PTE_R | PTE_A | PTE_D)
#define XO_S     (DATA_PPN | PTE_V | PTE_X | PTE_A | PTE_D)

    TEST_BEGIN "svyrg_order: Svyrg faults against page faults"
    SVYRG_SETUP
    SET_MS  MS_YRGE
    PUT_TAGGED 0

    // ---- Stores: step 10 under Svade ----
    S_ACCESS NO_D | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP_AT "sy tagged, YW = 1, YD = 0, D = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS NO_A | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP_AT "sy tagged, YW = 1, YD = 0, A = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS NO_AD | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP "sy tagged, YW = 1, YD = 0, A = D = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS NO_D | YRG | YW, amoswap.y a3, s2, (s3)
    EXPECT_TRAP "amoswap.y tagged, YW = 1, YD = 0, D = 0", CAUSE_CHERI_PTE_STORE, VA_T
    S_ACCESS NO_A | YRG | YW, sc.y a3, s2, (s3)
    EXPECT_TRAP "sc.y tagged, YW = 1, YD = 0, A = 0", CAUSE_CHERI_PTE_STORE, VA_T
    // The same pages without a tag, or with YD = 1: the plain page fault.
    S_ACCESS NO_D | YRG | YW, sy s4, 16(s3)
    EXPECT_TRAP "sy untagged, YW = 1, YD = 0, D = 0", CAUSE_STORE_PF, VA_T + 16
    S_ACCESS NO_A | YRG | YW, sd zero, 16(s3)
    EXPECT_TRAP "sd, YW = 1, YD = 0, A = 0", CAUSE_STORE_PF, VA_T + 16
    S_ACCESS NO_D | YRG | YW | YD, sy s2, 16(s3)
    EXPECT_TRAP "sy tagged, YW = 1, YD = 1, D = 0", CAUSE_STORE_PF, VA_T + 16
    // Step 9 comes before step 10: W = 0 with YD = 0 is a page fault.
    S_ACCESS RO_S | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP "sy tagged, YW = 1, YD = 0, W = 0", CAUSE_STORE_PF, VA_T + 16
    // Step 7 comes before steps 9 and 10.
    S_ACCESS RO_S | YRG, sy s2, 16(s3)
    EXPECT_TRAP "sy tagged, YW = 0, W = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS NO_A | YRG, sy s2, 16(s3)
    EXPECT_TRAP "sy tagged, YW = 0, A = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    // Step 6 comes before step 7: a user page from S without SUM.
    S_ACCESS DATA_PPN | RW_U | YRG, sy s2, 16(s3)
    EXPECT_TRAP "sy tagged, YW = 0, user page from S, SUM = 0", CAUSE_STORE_PF, VA_T + 16
    SET_MS  MS_SUM
    S_ACCESS DATA_PPN | RW_U | YRG, sy s2, 16(s3)
    EXPECT_TRAP "sy tagged, YW = 0, user page from S, SUM = 1", CAUSE_CHERI_PTE_STORE, VA_T + 16
    CLR_MS  MS_SUM
    // A supervisor page from U.
    U_ACCESS DATA_PPN | RW_S | YRG, sy s2, 16(s3)
    EXPECT_TRAP "U: sy tagged, YW = 0, supervisor page", CAUSE_STORE_PF, VA_T + 16

    // YW is a page permission even if the physical target cannot hold
    // tags. Use the device window at PA 0x40010000 and an IO mapping
    // of local RAM. Restore the address and PBMTE after the checks.
    CAPAT   s3, 0xc0010000
    S_ACCESS (0x40000 << 10) | PTE_V | PTE_R | PTE_A | PTE_D | YD, sy s2, 0(s3)
    EXPECT_TRAP_AT "sy tagged, device, YW = W = 0", CAUSE_CHERI_PTE_STORE, 0xc0010000
    S_ACCESS (0x40000 << 10) | RW_S | YD, sc.y a3, s2, (s3)
    EXPECT_TRAP_AT "sc.y tagged, device, YW = 0", CAUSE_CHERI_PTE_STORE, 0xc0010000
    li      t2, 1 << 62
    csrrs   t4, CSR_MENVCFG, t2
    S_ACCESS (2 << 61) | RW_S | YD, amoswap.y a3, s2, (s3)
    EXPECT_TRAP_AT "amoswap.y tagged, IO, YW = 0", CAUSE_CHERI_PTE_STORE, 0xc0010000
    csrw    CSR_MENVCFG, t4
    CAPAT   s3, VA_T
    S_ACCESS RW_S | YD, sy s2, 0(s3)
    EXPECT_TRAP_AT "sy tagged, unmapped PA, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T

    // ---- Loads: cause 35 is the lowest ----
    // (YR = 1, YRG = 1 against SYRG = 0: a stale generation.)
    S_ACCESS DATA_PPN | RW_S | YR | YRG | YW | YD, ly a3, 0(s3)
    EXPECT_TRAP_AT "ly, YRG stale (control)", CAUSE_CHERI_PTE_LOAD, VA_T
    S_ACCESS NO_A | YR | YRG | YW | YD, ly a3, 0(s3)
    EXPECT_TRAP "ly, YRG stale, A = 0", CAUSE_LOAD_PF, VA_T
    S_ACCESS XO_S | YR | YRG | YW | YD, ly a3, 0(s3)
    EXPECT_TRAP "ly, YRG stale, execute-only page", CAUSE_LOAD_PF, VA_T
    S_ACCESS DATA_PPN | RW_U | YR | YRG | YW | YD, ly a3, 0(s3)
    EXPECT_TRAP "ly, YRG stale, user page from S, SUM = 0", CAUSE_LOAD_PF, VA_T
    // A misaligned capability access is an access fault, before translation
    // (src/cheri/riscv-priv-integration.adoc:283-284).
    S_ACCESS DATA_PPN | RW_S | YR | YRG | YW | YD, ly a3, 8(s3)
    EXPECT_TRAP "ly misaligned, YRG stale", CAUSE_LOAD_ACCESS, VA_T + 8
    // The authority's bounds: CHERI load fault (33) first.
    yaddi   t5, s3, 0
    li      t2, 16
    ybndsw  t5, t5, t2
    S_ACCESS DATA_PPN | RW_S | YR | YRG | YW | YD, ly a3, 16(t5)
    CHECK_EQ "ly out of bounds, YRG stale: cause", a6, CAUSE_CHERI_LOAD
    // AMOSWAP.Y with an untagged value: the store half is clean, and a page
    // fault (W = 0) comes before 35.
    S_ACCESS RO_S | YR | YRG | YW | YD, amoswap.y a3, s4, (s3)
    EXPECT_TRAP "amoswap.y untagged, YRG stale, W = 0", CAUSE_STORE_PF, VA_T
    S_ACCESS DATA_PPN | RW_S | YR | YRG | YW | YD, amoswap.y a3, s4, (s3)
    EXPECT_TRAP_AT "amoswap.y untagged, YRG stale", CAUSE_CHERI_PTE_LOAD, VA_T
    // An LY through a page with YW = 0: the store fields do not matter.
    S_ACCESS DATA_PPN | RW_S | YR | YRG, ly a3, 0(s3)
    EXPECT_TRAP "ly, YRG stale, YW = 0", CAUSE_CHERI_PTE_LOAD, VA_T

    // Use an offset inside low RAM in slot 3. VA_T is 1 MiB into the
    // gigapage, beyond the end of local RAM. Both atomics require DDR.
    CAPAT   s3, 0xc0010000
    S_ACCESS RW_S | YR | YRG | YW | YD, lr.y a3, (s3)
    EXPECT_TRAP_AT "lr.y in low RAM, YRG stale", CAUSE_LOAD_ACCESS, 0xc0010000
    S_ACCESS RW_S | YR | YRG | YW | YD, amoswap.y a3, s4, (s3)
    EXPECT_TRAP_AT "amoswap.y untagged in low RAM, YRG stale", CAUSE_STORE_ACCESS, 0xc0010000

    csrw    CSR_SATP, zero
    TEST_END
