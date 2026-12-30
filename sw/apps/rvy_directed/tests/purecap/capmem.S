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

// Capability loads and stores: LY and SY round trip in DDR and in low RAM,
// tag clearing by partial overwrite, the C permission, alignment, the
// reserved rs1 = x0 forms, and every authorisation fault with its cause and
// xtval (the address for causes 33 and 34).
#include "rvy_test.h"

// A faulting access: expect the cause, mtval = the address in t4, and mepc at
// the instruction.
.macro FAULT_CASE name, cause, insn:vararg
    TRAP_ARM 801f
800: \insn
801: CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    LADDR   t5, 800b
    CHECK_RR "\name: mepc", s10, t5
.endm

    TEST_BEGIN "capmem: LY SY, tag clearing, authorisation faults"

    MKCAP   s1, DDR_SCRATCH, 0x100         // the object under test
    MKCAP   s2, DDR_SCRATCH2, 0x100        // authority for the memory used
    LABS    s3, ram_slots                  // low RAM
    li      t0, 0x100
    ybndsw  s3, s3, t0

    // Round trip, DDR.
    sy      s1, 0(s2)
    ly      a3, 0(s2)
    yeq     s0, a3, s1
    CHECK_EQ "ddr: ly returns what sy stored", s0, 1
    ld      a4, 0(s2)
    CHECK_EQ "ddr: low doubleword is the address", a4, DDR_SCRATCH
    ld      a4, 8(s2)
    yhir    a5, s1
    CHECK_RR "ddr: high doubleword is the metadata", a4, a5
    // Round trip, low RAM, with offsets.
    sy      s1, 32(s3)
    ly      a3, 32(s3)
    yeq     s0, a3, s1
    CHECK_EQ "low ram: ly returns what sy stored", s0, 1
    yaddi   a6, s3, 0x40
    sy      s1, -16(a6)
    ly      a3, 48(s3)
    yeq     s0, a3, s1
    CHECK_EQ "negative offset", s0, 1
    // A sealed capability and an untagged one.
    yseale  a3, s1
    sy      a3, 16(s2)
    ly      a4, 16(s2)
    yeq     s0, a4, a3
    CHECK_EQ "sealed round trip", s0, 1
    yhiw    a3, s1, a5
    sy      a3, 16(s2)
    ly      a4, 16(s2)
    ytagr   s0, a4
    CHECK_EQ "untagged store over a tagged slot: tag clear", s0, 0
    yeq     s0, a4, a3
    CHECK_EQ "untagged round trip", s0, 1
    sy      zero, 16(s2)
    ly      a4, 16(s2)
    yeq     s0, a4, zero
    CHECK_EQ "null round trip", s0, 1

    // Partial overwrite: any integer store into the 16 bytes clears the tag.
    sy      s1, 0(s2)
    sb      zero, 0(s2)
    ly      a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "sb at byte 0 clears the tag", s0, 0
    yhir    a4, a3
    CHECK_RR "sb at byte 0 keeps the other bytes", a4, a5
    sy      s1, 0(s2)
    sb      zero, 15(s2)
    ly      a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "sb at byte 15 clears the tag", s0, 0
    sy      s1, 0(s2)
    sh      zero, 6(s2)
    ly      a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "sh at byte 6 clears the tag", s0, 0
    sy      s1, 0(s2)
    sw      zero, 12(s2)
    ly      a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "sw at byte 12 clears the tag", s0, 0
    sy      s1, 0(s2)
    ld      a4, 8(s2)
    sd      a4, 8(s2)
    ly      a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "sd of the same value clears the tag", s0, 0
    yhir    a4, a3
    CHECK_RR "sd of the same value keeps the bits", a4, a5
    CHECK_RR "sd of the same value keeps the cursor", a3, s1
    // Neighbours are not affected.
    sy      s1, 16(s2)
    sb      zero, 15(s2)
    sb      zero, 32(s2)
    ly      a3, 16(s2)
    ytagr   s0, a3
    CHECK_EQ "stores next to the slot keep the tag", s0, 1
    // The same in low RAM.
    sy      s1, 0(s3)
    sb      zero, 8(s3)
    ly      a3, 0(s3)
    ytagr   s0, a3
    CHECK_EQ "low ram: sb clears the tag", s0, 0
    // A load does not change memory.
    sy      s1, 0(s2)
    lbu     a4, 3(s2)
    ld      a4, 0(s2)
    ly      a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "integer loads keep the tag", s0, 1

    // C permission.
    li      t2, PERM_C
    ypermc  a6, s2, t2
    sy      s1, 0(s2)
    ly      a3, 0(a6)
    ytagr   s0, a3
    CHECK_EQ "ly without C: tag clear", s0, 0
    CHECK_RR "ly without C: address", a3, s1
    yhir    a4, a3
    CHECK_RR "ly without C: metadata", a4, a5
    sy      s1, 16(a6)
    ly      a3, 16(s2)
    ytagr   s0, a3
    CHECK_EQ "sy without C: stored tag clear", s0, 0
    yhir    a4, a3
    CHECK_RR "sy without C: stored metadata", a4, a5

    // Authorisation faults. t4 = the address the access uses.
    ymv     t4, s2
    yhir    t2, s2
    yhiw    a6, s2, t2
    FAULT_CASE "ly untagged authority", CAUSE_CHERI_LOAD, ly a3, 0(a6)
    FAULT_CASE "sy untagged authority", CAUSE_CHERI_STORE, sy s1, 0(a6)
    FAULT_CASE "ld untagged authority", CAUSE_CHERI_LOAD, ld a3, 0(a6)
    FAULT_CASE "sd untagged authority", CAUSE_CHERI_STORE, sd a3, 0(a6)
    yseale  a6, s2
    FAULT_CASE "ly sealed authority", CAUSE_CHERI_LOAD, ly a3, 0(a6)
    FAULT_CASE "sy sealed authority", CAUSE_CHERI_STORE, sy s1, 0(a6)
    FAULT_CASE "lbu sealed authority", CAUSE_CHERI_LOAD, lbu a3, 0(a6)
    li      t2, PERM_R
    ypermc  a6, s2, t2
    FAULT_CASE "ly without R", CAUSE_CHERI_LOAD, ly a3, 0(a6)
    FAULT_CASE "lw without R", CAUSE_CHERI_LOAD, lw a3, 0(a6)
    TRAP_ARM 1f
    sy      s1, 0(a6)
1:  CHECK_NO_TRAP "sy without R"
    li      t2, PERM_W
    ypermc  a6, s2, t2
    FAULT_CASE "sy without W", CAUSE_CHERI_STORE, sy s1, 0(a6)
    FAULT_CASE "sb without W", CAUSE_CHERI_STORE, sb zero, 0(a6)
    TRAP_ARM 1f
    ly      a3, 0(a6)
1:  CHECK_NO_TRAP "ly without W"
    li      t2, 1 << 28
    yhir    t3, s2
    or      t3, t3, t2
    yhiw    a6, s2, t3
    FAULT_CASE "ly malformed authority", CAUSE_CHERI_LOAD, ly a3, 0(a6)
    // Bounds: the object is [DDR_SCRATCH2, +0x100).
    yaddi   t4, s2, 0x100
    FAULT_CASE "ly at the top", CAUSE_CHERI_LOAD, ly a3, 0x100(s2)
    FAULT_CASE "sy at the top", CAUSE_CHERI_STORE, sy s1, 0x100(s2)
    FAULT_CASE "lbu at the top", CAUSE_CHERI_LOAD, lbu a3, 0x100(s2)
    yaddi   t4, s2, 0xf8
    FAULT_CASE "ly straddling the top", CAUSE_CHERI_LOAD, ly a3, 0xf8(s2)
    FAULT_CASE "sy straddling the top", CAUSE_CHERI_STORE, sy s1, 0xf8(s2)
    yaddi   t4, s2, 0xfc
    FAULT_CASE "ld straddling the top", CAUSE_CHERI_LOAD, ld a3, 0xfc(s2)
    FAULT_CASE "sd straddling the top", CAUSE_CHERI_STORE, sd a3, 0xfc(s2)
    yaddi   t4, s2, -1
    FAULT_CASE "lbu below the base", CAUSE_CHERI_LOAD, lbu a3, -1(s2)
    FAULT_CASE "sb below the base", CAUSE_CHERI_STORE, sb zero, -1(s2)
    yaddi   t4, s2, -16
    FAULT_CASE "ly below the base", CAUSE_CHERI_LOAD, ly a3, -16(s2)
    TRAP_ARM 1f
    ly      a3, 0xf0(s2)
1:  CHECK_NO_TRAP "ly last slot"
    TRAP_ARM 1f
    lbu     a3, 0xff(s2)
1:  CHECK_NO_TRAP "lbu last byte"
    // A fault leaves the destination and memory alone.
    li      a3, 0x5a5a
    yaddi   t4, s2, 0x100
    FAULT_CASE "ly fault", CAUSE_CHERI_LOAD, ly a3, 0x100(s2)
    CHECK_EQ "ly fault: rd unchanged", a3, 0x5a5a

    // Alignment: a capability access must be 16-byte aligned (access fault
    // with the address), after the capability check.
    yaddi   t4, s2, 8
    FAULT_CASE "ly misaligned", CAUSE_LOAD_ACCESS, ly a3, 8(s2)
    FAULT_CASE "sy misaligned", CAUSE_STORE_ACCESS, sy s1, 8(s2)
    li      t2, PERM_R
    ypermc  a6, s2, t2
    yaddi   t4, a6, 8
    FAULT_CASE "ly misaligned without R: capability fault first", CAUSE_CHERI_LOAD, ly a3, 8(a6)

    // rs1 = x0 is reserved for every load and store in capability mode.
    TRAP_ARM 1f
    INSN32(0x0000157b)                      // ly a0, 0(zero)
1:  CHECK_TRAP "ly a0, 0(x0)", CAUSE_ILLEGAL
    CHECK_TVAL "ly a0, 0(x0)", 0x0000157b
    TRAP_ARM 1f
    INSN32(0x00a0207b)                      // sy a0, 0(zero)
1:  CHECK_TRAP "sy a0, 0(x0)", CAUSE_ILLEGAL
    CHECK_TVAL "sy a0, 0(x0)", 0x00a0207b
    TRAP_ARM 1f
    INSN32(0x00003503)                      // ld a0, 0(zero)
1:  CHECK_TRAP "ld a0, 0(x0)", CAUSE_ILLEGAL
    CHECK_TVAL "ld a0, 0(x0)", 0x00003503
    TRAP_ARM 1f
    INSN32(0x00a00023)                      // sb a0, 0(zero)
1:  CHECK_TRAP "sb a0, 0(x0)", CAUSE_ILLEGAL
    CHECK_TVAL "sb a0, 0(x0)", 0x00a00023
    CHECK_EQ "traps taken", s11, 30
    TEST_END

    .bss
    .balign 16
ram_slots: .zero 0x100
