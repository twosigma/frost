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

// Svyrg with the enable bit 0 is base RVY, and the reserved PTE bits.
//
// riscv-cheri f24621e3:
//   src/cheri/cheri-pte-ext.adoc:21-24  Svyrg is enabled by sstatus.YRGE;
//       with YRGE = 0 only pte.rvy[3] (Y, bit 58) has meaning
//   src/cheri/riscv-priv-integration.adoc:698-716  Y = 0: capability loads
//       clear the tag, tagged capability stores raise 36; :718-719 with
//       YRGE = 0 bits 57:55 are reserved, with the standard reserved
//       behaviour; :721 in a non-leaf PTE the whole field is reserved
//   src/supervisor.adoc:1612 (step 3 of the translation process)  a reserved
//       bit set is a page fault of the original access type (12, 13, 15),
//       found before the step 7 Y/YW check
// With YRGE = 0 the generation bits SYRG and UYRG change nothing. With
// YRGE = 1 bits 57:55 are the Svyrg fields, not reserved (integer accesses
// are used there so the fields' own effects do not show).
#include "rvy_test.h"
#include "svyrg.h"
#define BASE_S   (DATA_PPN | RW_S)
#define LINK     (2 << 30)                  /* slot 2: non-leaf */
#define VA_L     (LINK + 0x100000)
#define XSLOT    (4 << 30)                  /* slot 4: code again, for fetch */
#define CODE_X   (PTE_V | PTE_R | PTE_X | PTE_A | PTE_D)
#define PT_L1    (DDR_PT + 0x1000)          /* the second-level table */

// NONLEAF_CASE name, bits, cause: slot 2 points to PT_L1 (whose entry 0 is
// a 2 MiB leaf onto DDR_SCRATCH's 2 MiB) with the given RVY bits in the
// pointer; an LD through it from S.
.macro NONLEAF_CASE name, bits
    li      t2, PT_L1
    srli    t2, t2, 12
    slli    t2, t2, 10
    ori     t2, t2, PTE_V
    li      t3, \bits
    or      t2, t2, t3
    sd      t2, 16(s1)
    S_ACCESS BASE_S | PTE_Y, ld a3, 0(t4)
.endm

// FETCH_CASE bits: slot 4 maps PA 0 again (supervisor, R X) with the given
// RVY bits; S-mode jumps to fetch_target through it. a6 = cause, a7 =
// tval, a3 = 0x5a when the target ran, a4 = the VA of fetch_target.
.macro FETCH_CASE bits
    li      t2, CODE_X
    li      t3, \bits
    or      t2, t2, t3
    sd      t2, 32(s1)
    lui     t2, %hi(fetch_target)
    addi    t2, t2, %lo(fetch_target)
    li      t3, XSLOT
    add     t2, t2, t3
    yaddrw  t5, gp, t2
    mv      a4, t2
    li      a3, 0
    S_ACCESS BASE_S | PTE_Y, jalr t6, 0(t5)
.endm

    TEST_BEGIN "svyrg_base: YRGE = 0 is base RVY; reserved PTE bits"
    SVYRG_SETUP
    PT_AT   t4, PT_L1
    li      t2, DATA_PPN | RW_S | PTE_Y     // 2 MiB leaf at PA 0x8000_0000
    sd      t2, 0(t4)
    CAPAT   t4, VA_L + 0x1000               // (no macro touches t4)
    PUT_TAGGED 0
    PUT_UNTAGGED 16
    csrr    a3, CSR_MSTATUS
    srli    a3, a3, 59
    CHECK_EQ "YRGE, SYRG, UYRG are 0", a3, 0

    // ---- YRGE = 0: the Y bit alone ----
    S_ACCESS BASE_S | PTE_Y, sy s2, 32(s3)
    EXPECT_OK "YRGE = 0: sy tagged, Y = 1"
    S_ACCESS BASE_S | PTE_Y, ly a3, 0(s3)
    EXPECT_OK "YRGE = 0: ly, Y = 1"
    yeq     a4, a3, s2
    CHECK_EQ "YRGE = 0: ly, Y = 1: tag kept", a4, 1
    S_ACCESS BASE_S, sy s2, 32(s3)
    EXPECT_TRAP_AT "YRGE = 0: sy tagged, Y = 0", CAUSE_CHERI_PTE_STORE, VA_T + 32
    S_ACCESS BASE_S, sy s4, 32(s3)
    EXPECT_OK "YRGE = 0: sy untagged, Y = 0"
    S_ACCESS BASE_S, ly a3, 0(s3)
    EXPECT_OK "YRGE = 0: ly, Y = 0"
    ytagr   a4, a3
    CHECK_EQ "YRGE = 0: ly, Y = 0: tag cleared", a4, 0
    // Base RVY has no YD: a tagged store through a Y = 1 page with D = 0 is
    // a plain page fault, and A/D order is the standard one.
    S_ACCESS DATA_PPN | PTE_V | PTE_R | PTE_W | PTE_A | PTE_Y, sy s2, 32(s3)
    EXPECT_TRAP "YRGE = 0: sy tagged, Y = 1, D = 0", CAUSE_STORE_PF, VA_T + 32
    // The generation bits do nothing while YRGE = 0.
    SET_MS  MS_SYRG | MS_UYRG
    S_ACCESS BASE_S | PTE_Y, ly a3, 0(s3)
    EXPECT_OK "YRGE = 0, SYRG = UYRG = 1: ly, Y = 1"
    yeq     a4, a3, s2
    CHECK_EQ "YRGE = 0, SYRG = UYRG = 1: tag kept", a4, 1
    CLR_MS  MS_SYRG | MS_UYRG

    // ---- YRGE = 0: bits 57:55 are reserved ----
    S_ACCESS BASE_S | PTE_Y | YR, ld a3, 0(s3)
    EXPECT_TRAP_AT "YRGE = 0, bit 55: ld", CAUSE_LOAD_PF, VA_T
    S_ACCESS BASE_S | PTE_Y | YR, sd zero, 32(s3)
    EXPECT_TRAP "YRGE = 0, bit 55: sd", CAUSE_STORE_PF, VA_T + 32
    S_ACCESS BASE_S | PTE_Y | YRG, ly a3, 0(s3)
    EXPECT_TRAP "YRGE = 0, bit 56: ly", CAUSE_LOAD_PF, VA_T
    S_ACCESS BASE_S | YW, sy s2, 32(s3)
    EXPECT_TRAP "YRGE = 0, bit 57, Y = 0: sy tagged (page fault first)", CAUSE_STORE_PF, VA_T + 32
    S_ACCESS BASE_S | PTE_Y | YW, sd zero, 32(s3)
    EXPECT_TRAP "YRGE = 0, bit 57: sd", CAUSE_STORE_PF, VA_T + 32
    U_ACCESS DATA_PPN | RW_U | PTE_Y | YR, ld a3, 0(s3)
    EXPECT_TRAP "U, YRGE = 0, bit 55: ld", CAUSE_LOAD_PF, VA_T
    FETCH_CASE PTE_Y | YR
    CHECK_EQ "YRGE = 0, bit 55: fetch: cause", a6, CAUSE_FETCH_PF
    CHECK_RR "YRGE = 0, bit 55: fetch: tval", a7, a4
    FETCH_CASE PTE_Y
    EXPECT_OK "YRGE = 0: fetch (control)"
    CHECK_EQ "YRGE = 0: fetch (control) ran", a3, 0x5a
    // Non-leaf: the whole field is reserved.
    NONLEAF_CASE "YRGE = 0, non-leaf", 0
    EXPECT_OK "YRGE = 0: non-leaf without RVY bits (control)"
    NONLEAF_CASE "YRGE = 0, non-leaf", YD
    EXPECT_TRAP "YRGE = 0: non-leaf, bit 58", CAUSE_LOAD_PF, VA_L + 0x1000
    NONLEAF_CASE "YRGE = 0, non-leaf", YR
    EXPECT_TRAP "YRGE = 0: non-leaf, bit 55", CAUSE_LOAD_PF, VA_L + 0x1000

    // ---- YRGE = 1: bits 57:55 are fields ----
    SET_MS  MS_YRGE
    S_ACCESS BASE_S | YR, ld a3, 0(s3)
    EXPECT_OK "YRGE = 1, bit 55: ld"
    S_ACCESS BASE_S | YRG, ld a3, 0(s3)
    EXPECT_OK "YRGE = 1, bit 56: ld"
    S_ACCESS BASE_S | YW, sd zero, 32(s3)
    EXPECT_OK "YRGE = 1, bit 57: sd"
    S_ACCESS BASE_S | YR | YRG | YW | YD, sd zero, 32(s3)
    EXPECT_OK "YRGE = 1, bits 58:55: sd"
    FETCH_CASE YR | YRG | YW
    EXPECT_OK "YRGE = 1, bits 57:55: fetch"
    CHECK_EQ "YRGE = 1, bits 57:55: fetch ran", a3, 0x5a
    NONLEAF_CASE "YRGE = 1, non-leaf", YD
    EXPECT_TRAP "YRGE = 1: non-leaf, bit 58", CAUSE_LOAD_PF, VA_L + 0x1000
    NONLEAF_CASE "YRGE = 1, non-leaf", YW
    EXPECT_TRAP "YRGE = 1: non-leaf, bit 57", CAUSE_LOAD_PF, VA_L + 0x1000
    // Bits 60:59 and 54 stay reserved.
    S_ACCESS BASE_S | YW | YD | (1 << 59), ld a3, 0(s3)
    EXPECT_TRAP "YRGE = 1, bit 59: ld", CAUSE_LOAD_PF, VA_T
    S_ACCESS BASE_S | YW | YD | (1 << 54), ld a3, 0(s3)
    EXPECT_TRAP "YRGE = 1, bit 54: ld", CAUSE_LOAD_PF, VA_T
    // Back to 0: base RVY again (after SFENCE.VMA, :45).
    CLR_MS  MS_YRGE
    S_ACCESS BASE_S | PTE_Y | YR, ld a3, 0(s3)
    EXPECT_TRAP "YRGE back to 0, bit 55: ld", CAUSE_LOAD_PF, VA_T
    S_ACCESS BASE_S | YW | YD, sy s2, 32(s3)
    EXPECT_TRAP "YRGE back to 0, bit 57: sy tagged", CAUSE_STORE_PF, VA_T + 32
    csrw    CSR_SATP, zero
    j       done

    // Reached through slot 4 (VA = PA + 4 GiB); returns through t6.
    .balign 4
fetch_target:
    li      a3, 0x5a
    jalr    zero, 0(t6)

done:
    TEST_END
