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

// menvcfg.Y = 0 (the reset state): in S-mode the RVY opcode and the RVY CSRs
// are illegal, CSR accesses are XLEN, and execution is in integer pointer mode
// whatever PCC.P says; ddc and PCC still authorise.
#include "rvy_test.h"

.macro ILLEGAL_CASE name, bits
    TRAP_ARM 801f
    INSN32(\bits)
801: CHECK_TRAP "\name", CAUSE_ILLEGAL
    CHECK_TVAL "\name", \bits
.endm

    TEST_BEGIN "h_y_off_s: S-mode with menvcfg.Y = 0"
    MKCAP   s1, DDR_SCRATCH, 0x100
    li      s2, DDR_SCRATCH
    CAP_ON
    csrw    CSR_SSCRATCH, s1                // a whole capability
    CAP_OFF
    csrw    CSR_STIDC, s1
    li      t0, STATEEN_TIDC                // stidc is open to S-mode
    csrs    CSR_MSTATEEN0, t0
    csrr    a3, CSR_MENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "menvcfg.Y is 0", a3, 0
    // M-mode is enabled regardless.
    TRAP_ARM 1f
    ytagr   a3, gp
1:  CHECK_NO_TRAP "M: ytagr with menvcfg.Y = 0"

    // Enter S with a capability-mode PCC (P = 0): written whole to mepc.
    lla     t2, s_code
    yaddrw  a4, gp, t2
    li      t2, 0
    ymodew  a4, a4, t2
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPP_S
    csrs    CSR_MSTATUS, t0
    CAP_ON
    csrw    CSR_MEPC, a4
    CAP_OFF
    mret
s_code:
    // Integer behaviour although PCC.P = 0.
    auipc   a5, 0
    jal     a6, 1f
1:  li      a7, 0
    // The RVY opcode is not decoded.
    ILLEGAL_CASE "S: ytagr", 0xf44186fb         // ytagr a3, gp
    ILLEGAL_CASE "S: yaddi", 0x0044c6fb         // yaddi a3, s1, 4
    ILLEGAL_CASE "S: ymv", 0x060486fb           // ymv a3, s1
    ILLEGAL_CASE "S: ly", 0x000916fb            // ly a3, 0(s2)
    ILLEGAL_CASE "S: sy", 0x00d9207b            // sy a3, 0(s2)
    ILLEGAL_CASE "S: lr.y", 0x100936fb          // lr.y a3, (s2)
    ILLEGAL_CASE "S: ymodeswy", 0x5600007b
    ILLEGAL_CASE "S: ymodeswi", 0x5610007b
    ILLEGAL_CASE "S: ymoder", 0xf46486fb        // ymoder a3, s1
    ILLEGAL_CASE "S: ybndswi", 0xe084d6fb       // ybndswi a3, s1, 8
    // The CSRs RVY adds do not exist.
    ILLEGAL_CASE "S: csrr ddc", 0x03f026f3
    ILLEGAL_CASE "S: csrw ddc", 0x03f69073
    ILLEGAL_CASE "S: csrr stidc", 0x17f026f3
    ILLEGAL_CASE "S: csrr utidc", 0x07f026f3
    // Widened CSRs are XLEN.
    TRAP_ARM 1f
    csrr    a3, CSR_SSCRATCH
1:  CHECK_NO_TRAP "S: csrr sscratch"
    CHECK_EQ "S: sscratch reads as an address", a3, DDR_SCRATCH
    li      t2, DDR_SCRATCH + 0x10
    csrw    CSR_SSCRATCH, t2
    // Loads and stores go through ddc (the root here), rs1 = x0 included.
    TRAP_ARM 1f
    ld      a3, 0(s2)
1:  CHECK_NO_TRAP "S: ld through ddc"
    TRAP_ARM 1f
    lwu     a3, 0(zero)
1:  CHECK_NO_TRAP "S: lwu a3, 0(x0)"
    // The 16-bit reserved encodings are ordinary hints.
    TRAP_ARM 1f
    .2byte  0x0081, 0x0001                  // c.addi x1, 0
1:  CHECK_NO_TRAP "S: c.addi x1, 0"
    // An odd value written to sepc by code that knows nothing of RVY.
    lla     t2, s_code
    addi    t2, t2, 1
    csrw    CSR_SEPC, t2
    csrr    t5, CSR_SEPC
    TO_MMODE
    // The handler's return kept P = 0 in PCC, and M is always enabled: M is
    // in capability mode here.
    auipc   t6, 0
    ymodeswi
    ytagr   s0, t6
    CHECK_EQ "M resumed with P = 0: capability mode", s0, 1

    // What S left behind.
    ytagr   s0, a5
    CHECK_EQ "S: auipc gave an integer", s0, 0
    yhir    s0, a5
    CHECK_EQ "S: auipc result has no metadata", s0, 0
    ytagr   s0, a6
    CHECK_EQ "S: jal link is an integer", s0, 0
    ytagr   s0, a3
    CHECK_EQ "S: csrr sscratch gave no tag", s0, 0
    CAP_ON
    csrr    a3, CSR_SSCRATCH
    csrr    a4, CSR_MEPC
    CAP_OFF
    ytagr   s0, a3
    CHECK_EQ "S: csrw sscratch wrote the address, tag kept", s0, 1
    CHECK_EQ "S: csrw sscratch address", a3, DDR_SCRATCH + 0x10
    ymoder  s0, a4
    CHECK_EQ "the PCC S ran with had P = 0", s0, 0
    lla     t2, s_code
    CHECK_RR "S, Y = 0: odd sepc write reads back even", t5, t2
    CAP_ON
    csrr    a3, CSR_SEPC
    CAP_OFF
    ytagr   s0, a3
    CHECK_EQ "S, Y = 0: odd sepc write kept the tag of sepc", s0, 1

    // ddc still authorises with Y = 0: narrow it and fault in S.
    csrw    CSR_DDC, s1
    lla     t2, s_code2
    csrw    CSR_MEPC, t2                    // address only: P stays 0
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPP_S
    csrs    CSR_MSTATUS, t0
    mret
s_code2:
    TRAP_ARM 1f
    ld      a3, 0x100(s2)
1:  mv      a5, s8
    mv      a6, s9
    TRAP_ARM 1f
    sd      a3, 0xf8(s2)
1:  mv      a7, s8
    TRAP_ARM 1f
    ecall
1:  ymodeswi
    csrw    CSR_DDC, gp
    CHECK_EQ "S, Y = 0: load outside ddc", a5, CAUSE_CHERI_LOAD
    CHECK_EQ "S, Y = 0: mtval", a6, DDR_SCRATCH + 0x100
    CHECK_EQ "S, Y = 0: store inside ddc", a7, -1

    // menvcfg.Y = 1: the same instructions work in S.
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrr    a3, CSR_MENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "menvcfg.Y set", a3, ENVCFG_Y
    ENTER_LOWER MSTATUS_MPP_S, s_code3
s_code3:
    // The PCC S ran with has had P = 0 since the first entry; with Y = 1
    // that now means capability mode.
    auipc   a5, 0
    ymodeswi
    ytagr   s0, a5
    CHECK_EQ "S, Y = 1: PCC.P = 0 now means capability mode", s0, 1
    TRAP_ARM 1f
    ytagr   a3, gp
1:  CHECK_NO_TRAP "S, Y = 1: ytagr"
    TRAP_ARM 1f
    csrr    a3, CSR_DDC
1:  CHECK_NO_TRAP "S, Y = 1: csrr ddc"
    TRAP_ARM 1f
    csrr    a3, CSR_STIDC
1:  CHECK_NO_TRAP "S, Y = 1: csrr stidc"
    yeq     s0, a3, s1
    CHECK_EQ "S, Y = 1: stidc is whole", s0, 1
    TO_MMODE
    TEST_END
