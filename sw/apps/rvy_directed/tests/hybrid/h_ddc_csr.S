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

// The ddc CSR: always YLEN (also in integer pointer mode), no ASR needed, XLEN
// forms write the address.
#include "rvy_test.h"
    TEST_BEGIN "h_ddc_csr: ddc reads and writes"

    MKCAP   s1, DDR_SCRATCH, 0x100
    // Integer pointer mode: csrrw moves whole capabilities.
    csrrw   a3, CSR_DDC, s1
    csrrw   a4, CSR_DDC, a3
    yeq     s0, a3, gp
    CHECK_EQ "integer pointer mode: csrrw returns the old ddc whole", s0, 1
    yeq     s0, a4, s1
    CHECK_EQ "integer pointer mode: csrrw wrote the whole capability", s0, 1
    csrr    a3, CSR_DDC
    yeq     s0, a3, gp
    CHECK_EQ "integer pointer mode: csrr reads ddc whole", s0, 1
    // Capability mode: the same.
    CAP_ON
    csrrw   a3, CSR_DDC, s1
    csrrw   a4, CSR_DDC, a3
    csrr    a5, CSR_DDC
    CAP_OFF
    yeq     s0, a3, gp
    CHECK_EQ "capability mode: csrrw returns the old ddc whole", s0, 1
    yeq     s0, a4, s1
    CHECK_EQ "capability mode: csrrw wrote the whole capability", s0, 1
    yeq     s0, a5, gp
    CHECK_EQ "capability mode: csrr reads ddc whole", s0, 1
    // XLEN forms write the address and keep the metadata. With the root in
    // ddc every address is representable.
    li      t2, 0x1000
    csrs    CSR_DDC, t2
    csrr    a3, CSR_DDC
    ytagr   s0, a3
    CHECK_EQ "csrrs on the root: tag kept", s0, 1
    CHECK_EQ "csrrs on the root: address", a3, 0x1000
    yhir    s0, a3
    CHECK_EQ "csrrs on the root: metadata kept", s0, META_ROOT_I
    // The address of ddc plays no part in an access: rs1 + offset is the
    // address.
    lla     t3, word
    li      t5, 0x77
    sd      t5, 0(t3)
    ld      a4, 0(t3)
    csrc    CSR_DDC, t2
    CHECK_EQ "an access does not add ddc's address", a4, 0x77
    csrr    a3, CSR_DDC
    yeq     s0, a3, gp
    CHECK_EQ "csrrc restores ddc", s0, 1
    csrwi   CSR_DDC, 8
    csrr    a3, CSR_DDC
    CHECK_EQ "csrrwi writes the address", a3, 8
    ytagr   s0, a3
    CHECK_EQ "csrrwi on the root: tag kept", s0, 1
    csrw    CSR_DDC, gp
    // A bounded ddc and an address write outside its representable range.
    // (No memory is touched while ddc is narrow.)
    csrw    CSR_DDC, s1
    csrwi   CSR_DDC, 8
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    ytagr   s0, a3
    CHECK_EQ "csrrwi on a bounded ddc, unrepresentable: tag clear", s0, 0
    CHECK_EQ "csrrwi on a bounded ddc: address", a3, 8
    yhir    a4, a3
    yhir    a5, s1
    CHECK_RR "csrrwi on a bounded ddc: metadata kept", a4, a5
    // Sealed and untagged values are stored as they are.
    yseale  s2, s1
    csrw    CSR_DDC, s2
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    yeq     s0, a3, s2
    CHECK_EQ "sealed capability stored whole", s0, 1
    csrw    CSR_DDC, zero
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    yeq     s0, a3, zero
    CHECK_EQ "null stored", s0, 1
    // csrrs with x0 reads without writing.
    csrrs   a3, CSR_DDC, zero
    yeq     s0, a3, gp
    CHECK_EQ "csrrs x0", s0, 1

    // No ASR is needed. This block is last: the program has no way back to
    // a PCC with ASR through an integer-pointer-mode trap handler (which writes
    // only the address of mepc), and needs none to finish.
    lla     a6, no_asr
    yaddrw  a6, gp, a6
    li      t2, PERM_ASR
    ypermc  a6, a6, t2
    li      t2, 0
    ymodew  a6, a6, t2
    CAP_ON
    jr      a6
no_asr:
    csrrw   a3, CSR_DDC, s1                 // legal without ASR
    csrrw   a4, CSR_DDC, a3
    auipc   s7, 0
    yaddi   s7, s7, 16
    li      s8, -1
    csrr    a5, CSR_MSTATUS                 // needs ASR: illegal
    ymv     a7, s8
    auipc   a6, 0
    CAP_OFF
    ypermr  s0, a6
    CHECK_EQ "PCC has no ASR", s0, PERM_ROOT & ~PERM_ASR
    yeq     s0, a3, gp
    CHECK_EQ "without ASR: ddc read", s0, 1
    yeq     s0, a4, s1
    CHECK_EQ "without ASR: ddc written", s0, 1
    CHECK_EQ "without ASR: mstatus is illegal", a7, CAUSE_ILLEGAL
    // Integer pointer mode, still without ASR.
    csrr    a3, CSR_DDC
    yeq     s0, a3, gp
    CHECK_EQ "integer pointer mode without ASR: ddc read", s0, 1
    TRAP_ARM 1f
    csrr    a5, CSR_MSCRATCH
1:  CHECK_TRAP "integer pointer mode without ASR: mscratch is illegal", CAUSE_ILLEGAL
    TEST_END
    .bss
    .balign 16
word: .zero 16
