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

// mtvec and stvec: whole-capability writes; in Vectored mode the highest
// vector (base + 4 x HICAUSE) must be representable or the tag is cleared;
// sealed and untagged writes; trap entry through a vectored mtvec.
#include "rvy_test.h"

.macro TVEC_CASES name, csr
    // Exponent 0 capability at the code: representable up to base + 0x2fff.
    LADDR   s1, vec_base
    ybndswi s2, s1, 64
    csrw    \csr, s2
    csrr    a3, \csr
    yeq     s0, a3, s2
    CHECK_EQ "\name: direct, bounded: stored whole", s0, 1
    yaddi   s3, s2, 1
    csrw    \csr, s3
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: vectored, in range: tag kept", s0, 1
    andi    a4, a3, 3
    CHECK_EQ "\name: vectored: mode bits read back", a4, 1
    // Base near the end of the representable range. HICAUSE is 13 (counter
    // overflow interrupt), so base + 52 must be representable.
    li      t2, 0x2fc8
    yadd    s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "\name: base+0x2fc8 is representable", s0, 1
    csrw    \csr, s3
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: direct near the limit: tag kept", s0, 1
    yaddi   a5, s3, 1
    csrw    \csr, a5
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: vectored, base+52 representable: tag kept", s0, 1
    yaddi   a5, s3, 5
    csrw    \csr, a5
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: vectored, base+52 unrepresentable: tag clear", s0, 0
    yaddi   a6, s3, 4
    andi    a4, a3, -4
    CHECK_RR "\name: vectored, unrepresentable: address kept", a4, a6
    // The same decided by an XLEN write (the mode bit set with CSRRS).
    yaddi   a5, s3, 4
    csrw    \csr, a5
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: direct at base+4: tag kept", s0, 1
    csrsi   \csr, 1
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrsi to vectored, unrepresentable: tag clear", s0, 0
    // Sealed and untagged values.
    yseale  a5, s2
    csrw    \csr, a5
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: sealed write: tag clear", s0, 0
    yhir    t2, s2
    yhiw    a5, s2, t2
    csrw    \csr, a5
    csrr    a3, \csr
    yeq     s0, a3, a5
    CHECK_EQ "\name: untagged write stored", s0, 1
    // An XLEN write keeps the metadata.
    csrw    \csr, s2
    li      t2, 0x40
    csrs    \csr, t2
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrs keeps the tag", s0, 1
    yhir    a4, a3
    yhir    a5, s2
    CHECK_RR "\name: csrrs keeps the metadata", a4, a5
.endm

    TEST_BEGIN "tvec: mtvec and stvec capability writes, vectored range check"
    csrr    s4, CSR_MTVEC                   // the harness handler
    ytagr   s0, s4
    CHECK_EQ "mtvec reads back tagged", s0, 1
    TVEC_CASES "stvec", CSR_STVEC
    TVEC_CASES "mtvec", CSR_MTVEC

    // An exception through a vectored mtvec enters at the base.
    yaddi   a5, s4, 1
    csrw    CSR_MTVEC, a5
    TRAP_ARM 1f
    INSN32(0)
1:  CHECK_TRAP "exception through vectored mtvec", CAUSE_ILLEGAL
    csrw    CSR_MTVEC, s4
    // A trap through an untagged mtvec faults at the handler: with the tag
    // gone the hart cannot recover, so this is checked through stvec with the
    // M handler behind it.
    li      t2, 1 << CAUSE_ILLEGAL
    csrw    CSR_MEDELEG, t2
    LADDR   s1, vec_base
    yhir    t2, s1
    yhiw    a5, s1, t2
    csrw    CSR_STVEC, a5
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    TRAP_ARM 1f
    INSN32(0)
1:  CHECK_TRAP "S trap through an untagged stvec: fetch fault in M", CAUSE_CHERI_FETCH
    CHECK_TVAL "S trap through an untagged stvec", 0
    LADDR   t3, vec_base
    CHECK_RR "mepc is the S handler address", s10, t3
    TO_MMODE
    csrr    a3, CSR_SCAUSE
    CHECK_EQ "scause of the first trap", a3, CAUSE_ILLEGAL
    j       2f
    .balign 4
vec_base:
    .rept 16
    nop
    .endr
2:
    TEST_END
