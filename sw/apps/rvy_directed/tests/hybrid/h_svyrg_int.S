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

// Svyrg in integer pointer mode (hybrid build): SY, LY, AMOSWAP.Y authorised
// by ddc meet the same PTE rules as in capability mode. With YRGE = 1:
// tagged store and YW = 0, or YW = 1 and YD = 0 (also with D = 0, the Svade
// order) -> 36; YR = 1 with a stale generation -> 35;
// YR = 0, YRG = 0 clears the loaded tag; a ddc without C neither faults nor
// keeps tags (riscv-cheri f24621e3, src/cheri/cheri-pte-ext.adoc:70-74,
// :80-94, :138-172, :234-238; the authority in integer pointer mode is ddc).
#include "rvy_test.h"
#include "../purecap/svyrg.h"
#define FULL_S   (DATA_PPN | RW_S | YW | YD)

.macro DDC_NOC
    csrw    CSR_DDC, t5
.endm

    TEST_BEGIN "h_svyrg_int: Svyrg in integer pointer mode"
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrs    CSR_SENVCFG, t2
    SVYRG_SETUP
    li      s3, VA_T                        // integer address, authority ddc
    li      t2, PERM_C
    ypermc  t5, gp, t2                      // ddc without C
    SET_MS  MS_YRGE
    PUT_TAGGED 0

    // ---- S-mode ----
    S_ACCESS FULL_S, sy s2, 16(s3)
    EXPECT_OK "S: sy tagged, YW = YD = 1"
    S_ACCESS DATA_PPN | RW_S | YRG, sy s2, 16(s3)
    EXPECT_TRAP_AT "S: sy tagged, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS DATA_PPN | RW_S | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP_AT "S: sy tagged, YW = 1, YD = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS DATA_PPN | PTE_V | PTE_R | PTE_W | PTE_A | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP "S: sy tagged, YW = 1, YD = 0, D = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    S_ACCESS DATA_PPN | RW_S | YRG, sy s4, 16(s3)
    EXPECT_OK "S: sy untagged, YW = 0"
    S_ACCESS FULL_S | YR | YRG, ly a3, 0(s3)
    EXPECT_TRAP_AT "S: ly, YRG stale", CAUSE_CHERI_PTE_LOAD, VA_T
    S_ACCESS FULL_S, ly a3, 0(s3)
    EXPECT_OK "S: ly, YR = 0, YRG = 0"
    ytagr   a4, a3
    CHECK_EQ "S: ly, YR = 0, YRG = 0: tag cleared", a4, 0
    S_ACCESS FULL_S | YR, ly a3, 0(s3)
    EXPECT_OK "S: ly, YR = 1, YRG = SYRG"
    yeq     a4, a3, s2
    CHECK_EQ "S: ly, YRG = SYRG: tag kept", a4, 1
    S_ACCESS DATA_PPN | RW_S | YR | YRG, amoswap.y a3, s2, (s3)
    EXPECT_TRAP "S: amoswap.y tagged, YW = 0 and YRG stale", CAUSE_CHERI_PTE_STORE, VA_T
    // ddc without C: no tag stored, no tag loaded, no Svyrg fault.
    S_ACCESS_PRE DATA_PPN | RW_S | YR | YRG, DDC_NOC, sy s2, 32(s3)
    csrw    CSR_DDC, gp
    EXPECT_OK "S: sy tagged, ddc without C, YW = 0"
    S_ACCESS_PRE FULL_S | YR | YRG, DDC_NOC, ly a3, 0(s3)
    csrw    CSR_DDC, gp
    EXPECT_OK "S: ly, ddc without C, YRG stale"
    ytagr   a4, a3
    CHECK_EQ "S: ly, ddc without C: tag cleared", a4, 0

    // ---- U-mode, user pages ----
    U_ACCESS DATA_PPN | RW_U | YRG, sy s2, 16(s3)
    EXPECT_TRAP_AT "U: sy tagged, YW = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    U_ACCESS DATA_PPN | RW_U | YRG | YW, sy s2, 16(s3)
    EXPECT_TRAP "U: sy tagged, YW = 1, YD = 0", CAUSE_CHERI_PTE_STORE, VA_T + 16
    SET_MS  MS_UYRG
    U_ACCESS DATA_PPN | RW_U | YR | YW | YD, ly a3, 0(s3)
    EXPECT_TRAP_AT "U: ly, YRG = 0, UYRG = 1", CAUSE_CHERI_PTE_LOAD, VA_T
    U_ACCESS DATA_PPN | RW_U | YR | YRG | YW | YD, ly a3, 0(s3)
    EXPECT_OK "U: ly, YRG = UYRG = 1"
    yeq     a4, a3, s2
    CHECK_EQ "U: ly, YRG = UYRG: tag kept", a4, 1
    csrw    CSR_SATP, zero
    TEST_END

    .bss
    .balign 4096
pt_root: .zero 4096
