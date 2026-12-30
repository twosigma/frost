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

// Bounds: YBNDSW, YBNDSRW, YBNDSWI and YAMASK at the exponent boundaries, for
// exact and inexact requests, against the parent's bounds, and at the top of
// the address space.
#include "rvy_test.h"

// One request (address A, length L) from the root. YBNDSRW must give a tagged
// capability that covers the request; YBNDSW must give the same bounds field
// and a tag exactly when the rounded bounds equal the request. EXACT is what
// this program expects of that (1 or 0).
.macro BOUNDS_CASE name, A, L, EXACT
    CAPAT   s1, \A
    li      s2, \L
    ybndsrw s3, s1, s2
    ytagr   s0, s3
    CHECK_EQ "\name: ybndsrw tag", s0, 1
    ybaser  a3, s3
    ytopr   a4, s3
    sltu    s0, s1, a3
    CHECK_EQ "\name: base at or below the address", s0, 0
    add     a5, s1, s2
    sltu    s0, a4, a5
    CHECK_EQ "\name: top at or above the request", s0, 0
    xor     a6, a3, s1
    xor     a7, a4, a5
    or      a6, a6, a7
    seqz    a6, a6
    CHECK_EQ "\name: exact", a6, \EXACT
    ybndsw  s4, s1, s2
    ytagr   s0, s4
    CHECK_EQ "\name: ybndsw tag", s0, \EXACT
    yhir    a3, s3
    yhir    a4, s4
    CHECK_RR "\name: same bounds field", a4, a3
    CHECK_RR "\name: address kept", s4, s1
.endm

    TEST_BEGIN "ybounds: YBNDSW YBNDSRW YBNDSWI YAMASK"

    // YAMASK: the alignment a length needs.
    yamask  s0, zero
    CHECK_EQ "yamask 0", s0, -1
    li      t2, 4095
    yamask  s0, t2
    CHECK_EQ "yamask 4095", s0, -1
    li      t2, 4096
    yamask  s0, t2
    CHECK_EQ "yamask 4096", s0, -8
    li      t2, 8191
    yamask  s0, t2
    // 8191 rounds up to 8192, which needs the next exponent.
    CHECK_EQ "yamask 8191", s0, -16
    li      t2, 8192
    yamask  s0, t2
    CHECK_EQ "yamask 8192", s0, -16
    li      t2, 1 << 20
    yamask  s0, t2
    CHECK_EQ "yamask 2^20", s0, -(1 << 11)
    li      t2, 1 << 63
    yamask  s0, t2
    CHECK_EQ "yamask 2^63", s0, -(1 << 54)
    li      t2, -1
    yamask  s0, t2
    CHECK_EQ "yamask all ones", s0, -(1 << 55)

    BOUNDS_CASE "len 0", DDR_SCRATCH + 1, 0, 1
    BOUNDS_CASE "len 1 odd address", DDR_SCRATCH + 1, 1, 1
    BOUNDS_CASE "len 4095 odd address", DDR_SCRATCH + 1, 4095, 1
    BOUNDS_CASE "len 4096 aligned 8", DDR_SCRATCH + 8, 4096, 1
    BOUNDS_CASE "len 4096 aligned 4", DDR_SCRATCH + 4, 4096, 0
    BOUNDS_CASE "len 4097 aligned 8", DDR_SCRATCH + 8, 4097, 0
    BOUNDS_CASE "len 8184 aligned 8", DDR_SCRATCH + 8, 8184, 1
    BOUNDS_CASE "len 8191 aligned 8", DDR_SCRATCH + 8, 8191, 0
    BOUNDS_CASE "len 8192 aligned 16", DDR_SCRATCH + 16, 8192, 1
    BOUNDS_CASE "len 8192 aligned 8", DDR_SCRATCH + 8, 8192, 0
    BOUNDS_CASE "len 2^20 aligned", DDR_SCRATCH, 1 << 20, 1
    BOUNDS_CASE "len 2^20+1", DDR_SCRATCH, (1 << 20) + 1, 0
    BOUNDS_CASE "len 2^32 aligned", 1 << 32, 1 << 32, 1
    BOUNDS_CASE "len 2^32 unaligned", (1 << 32) + (1 << 20), 1 << 32, 0
    BOUNDS_CASE "len 2^62", 1 << 62, 1 << 62, 1
    BOUNDS_CASE "len 2^63 at 0", 0, 1 << 63, 1
    BOUNDS_CASE "len 2^64-2^54 at 0", 0, -(1 << 54), 1

    // Requests that reach or pass 2^64.
    li      t2, 1 << 63
    yaddrw  s1, gp, t2
    ybndsw  s3, s1, t2
    ytagr   s0, s3
    CHECK_EQ "upper half: tag", s0, 1
    ybaser  s0, s3
    CHECK_EQ "upper half: base", s0, 1 << 63
    ytopr   s0, s3
    CHECK_EQ "upper half: top saturates", s0, -1
    ylenr   s0, s3
    CHECK_EQ "upper half: length", s0, 1 << 63
    li      t2, -1
    yaddrw  s1, gp, zero
    ybndsw  s3, s1, t2
    ytagr   s0, s3
    CHECK_EQ "2^64-1 at 0: ybndsw inexact", s0, 0
    ybndsrw s3, s1, t2
    ytagr   s0, s3
    CHECK_EQ "2^64-1 at 0: ybndsrw tag", s0, 1
    ylenr   s0, s3
    CHECK_EQ "2^64-1 at 0: rounded length saturates", s0, -1
    li      t2, -0x1000
    yaddrw  s1, gp, t2
    li      t2, 0x1000
    ybndsw  s3, s1, t2
    ytagr   s0, s3
    CHECK_EQ "last page: tag", s0, 1
    ytopr   s0, s3
    CHECK_EQ "last page: top saturates", s0, -1
    ylenr   s0, s3
    CHECK_EQ "last page: length", s0, 0x1000
    li      t2, 0x2000
    ybndsw  s3, s1, t2
    ytagr   s0, s3
    CHECK_EQ "past 2^64: ybndsw tag clear", s0, 0
    ybndsrw s3, s1, t2
    ytagr   s0, s3
    CHECK_EQ "past 2^64: ybndsrw tag clear", s0, 0

    // Against the parent's bounds.
    MKCAP   s1, DDR_SCRATCH, 0x100
    yaddi   s2, s1, 0x80
    li      t2, 0x80
    ybndsw  s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "child up to the parent's top", s0, 1
    li      t2, 0x81
    ybndsw  s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "child one byte past the top", s0, 0
    ybndsrw s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "ybndsrw child one byte past the top", s0, 0
    ylenr   s0, s3
    CHECK_EQ "untagged result still has the requested bounds", s0, 0x81
    yaddi   s2, s1, 0x100
    ybndsw  s3, s2, zero
    ytagr   s0, s3
    CHECK_EQ "zero length at the parent's top", s0, 1
    li      t2, 1
    ybndsw  s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "one byte at the parent's top", s0, 0
    yaddi   s2, s1, -1
    ybndsw  s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "one byte below the parent's base", s0, 0
    yseale  s2, s1
    ybndsw  s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "sealed parent", s0, 0
    ybndsrw s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "ybndsrw sealed parent", s0, 0
    yhir    t3, s1
    yhiw    s2, s1, t3
    ybndsw  s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "untagged parent", s0, 0
    ylenr   s0, s3
    CHECK_EQ "untagged parent: bounds still set", s0, 1
    // A parent that rounding would exceed: 4104 bytes at an address aligned
    // to 8; a child of 4097 at +8 rounds to 4104 and ends past the parent.
    MKCAP   s1, DDR_SCRATCH, 4104
    yaddi   s2, s1, 8
    li      t2, 4096
    ybndsrw s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "ybndsrw rounded inside the parent", s0, 1
    li      t2, 4090
    ybndsrw s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "ybndsrw exact request inside", s0, 1
    li      t2, 4097
    ybndsrw s3, s2, t2
    ytagr   s0, s3
    CHECK_EQ "ybndsrw request past the parent", s0, 0

    // YBNDSWI: the four immediate forms.
    CAPAT   s1, DDR_SCRATCH + 1
    ybndswi s3, s1, 1
    ylenr   s0, s3
    CHECK_EQ "ybndswi 1", s0, 1
    ytagr   s0, s3
    CHECK_EQ "ybndswi 1 tag", s0, 1
    ybndswi s3, s1, 255
    ylenr   s0, s3
    CHECK_EQ "ybndswi 255", s0, 255
    ybndswi s3, s1, 264
    ylenr   s0, s3
    CHECK_EQ "ybndswi 264", s0, 264
    ybndswi s3, s1, 496
    ylenr   s0, s3
    CHECK_EQ "ybndswi 496", s0, 496
    ybndswi s3, s1, 512
    ylenr   s0, s3
    CHECK_EQ "ybndswi 512", s0, 512
    ybndswi s3, s1, 4080
    ylenr   s0, s3
    CHECK_EQ "ybndswi 4080", s0, 4080
    ytagr   s0, s3
    CHECK_EQ "ybndswi 4080 odd address: exact", s0, 1
    ybndswi s3, s1, 4096
    ylenr   s0, s3
    CHECK_EQ "ybndswi 4096 odd address: rounded length", s0, 4104
    ytagr   s0, s3
    CHECK_EQ "ybndswi 4096 odd address: inexact, tag clear", s0, 0
    CAPAT   s1, DDR_SCRATCH
    ybndswi s3, s1, 4096
    ytagr   s0, s3
    CHECK_EQ "ybndswi 4096 aligned: tag", s0, 1
    ylenr   s0, s3
    CHECK_EQ "ybndswi 4096 aligned: length", s0, 4096
    // The same by encoding: immediate field 0 is 4096, 0x1ff is 4080, 0x100
    // is 256, 0x110 is 264 (ybndswi s3, s1, <field>).
    INSN32(0xe004d9fb)
    ylenr   s0, s3
    CHECK_EQ "ybndswi field 0x000", s0, 4096
    INSN32(0xfff4d9fb)
    ylenr   s0, s3
    CHECK_EQ "ybndswi field 0x1ff", s0, 4080
    INSN32(0xf004d9fb)
    ylenr   s0, s3
    CHECK_EQ "ybndswi field 0x100", s0, 256
    INSN32(0xf104d9fb)
    ylenr   s0, s3
    CHECK_EQ "ybndswi field 0x110", s0, 264
    INSN32(0xe014d9fb)
    ylenr   s0, s3
    CHECK_EQ "ybndswi field 0x001", s0, 1
    // Bits 31:29 other than 111 with funct3 101 are not YBNDSWI.
    TRAP_ARM 1f
    INSN32(0x0014d9fb)
1:  CHECK_TRAP "funct3 101 with bits 31:29 = 000", CAUSE_ILLEGAL
    CHECK_TVAL "funct3 101 with bits 31:29 = 000", 0x0014d9fb
    TEST_END
