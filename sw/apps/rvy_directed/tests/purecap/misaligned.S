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

// Misaligned integer loads and stores in DDR (FROST's misaligned-access
// engine completes them): a store clears the tag of every granule it
// writes, up to two, and of no other; a load returns the bytes, untagged,
// and changes no tag; the authority covers every byte of the access; a
// misaligned capability-width access is an access fault (5 or 7), never
// emulated. Low RAM is not used: FROST traps a misaligned access there.
#include "rvy_test.h"

#define MA_BASE 0x80210000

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

// CHECK_TAG name, value, offset[, base]: the tag of the granule at
// base+offset (base s2 by default).
.macro CHECK_TAG name, value, offset, base=s2
    ly      a3, \offset(\base)
    ytagr   s0, a3
    CHECK_EQ "\name", s0, \value
.endm

// FILL offset[, base]: capabilities in the four granules from base+offset.
.macro FILL offset, base=s2
    sy      s1, \offset(\base)
    sy      s1, \offset+0x10(\base)
    sy      s1, \offset+0x20(\base)
    sy      s1, \offset+0x30(\base)
.endm

// STORE_CASE name, sinsn, linsn, offset, gfirst, value: FILL at gfirst -
// 0x10 (the granules gfirst - 0x10 to gfirst + 0x20), run the misaligned
// store sinsn at s2+offset, whose bytes lie in the granules gfirst and
// gfirst + 0x10, read it back with linsn at the same address, and check the
// value and the four tags.
.macro STORE_CASE name, sinsn, linsn, offset, gfirst, value, base=s2
    FILL    \gfirst - 0x10, \base
    li      t2, \value
    TRAP_ARM 1f
    \sinsn  t2, \offset(\base)
    \linsn  a4, \offset(\base)
1:  CHECK_NO_TRAP "\name"
    CHECK_RR "\name: value", a4, t2
    CHECK_TAG "\name: granule below keeps its tag", 1, \gfirst - 0x10, \base
    CHECK_TAG "\name: first granule written", 0, \gfirst, \base
    CHECK_TAG "\name: second granule written", 0, \gfirst + 0x10, \base
    CHECK_TAG "\name: granule above keeps its tag", 1, \gfirst + 0x20, \base
.endm

    TEST_BEGIN "misaligned: engine accesses, tags and authority"

    MKCAP   s1, DDR_SCRATCH, 0x100         // a capability to store
    MKCAP   s2, MA_BASE, 0x2000            // the memory used (two pages)
    yhir    s3, s1                         // its metadata
    MKCAP   s4, MA_BASE + 0xf00, 0x200     // around the page boundary

    // Stores across a granule, a 32-byte sector, a 64-byte line and a page.
    STORE_CASE "sd across a granule", sd, ld, 0x10c, 0x100, 0x1122334455667788
    STORE_CASE "sw across a granule", sw, lw, 0x20e, 0x200, 0x0a0b0c0d
    STORE_CASE "sh across a granule", sh, lh, 0x30f, 0x300, 0x00007e81
    STORE_CASE "sd across a sector", sd, ld, 0x41c, 0x410, 0x0102030405060708
    STORE_CASE "sd across a line", sd, ld, 0x53a, 0x530, 0x7766554433221100
    STORE_CASE "sw across a line", sw, lw, 0x63e, 0x630, 0x13579bdf
    STORE_CASE "sd across a page", sd, ld, 0xfd, 0xf0, 0x0f1e2d3c4b5a6978, s4
    // A misaligned store inside one granule clears that granule only.
    FILL    0x700
    li      t2, 0x55aa55aa
    TRAP_ARM 1f
    sw      t2, 0x711(s2)
    lwu     a4, 0x711(s2)
1:  CHECK_NO_TRAP "sw inside a granule"
    CHECK_RR "sw inside a granule: value", a4, t2
    CHECK_TAG "sw inside a granule: granule below keeps its tag", 1, 0x700
    CHECK_TAG "sw inside a granule: granule written", 0, 0x710
    CHECK_TAG "sw inside a granule: granule above keeps its tag", 1, 0x720
    // The bytes next to a misaligned store are unchanged.
    ld      a4, 0x718(s2)
    CHECK_RR "sw inside a granule: high dword unchanged", a4, s3

    // Loads across a granule: the bytes of the two capabilities, untagged;
    // memory keeps its tags.
    FILL    0x780
    TRAP_ARM 1f
    ld      a4, 0x78c(s2)
1:  CHECK_NO_TRAP "ld across a granule"
    srli    t2, s3, 32
    li      t3, DDR_SCRATCH << 32
    or      t2, t2, t3
    CHECK_RR "ld across a granule: value", a4, t2
    ytagr   s0, a4
    CHECK_EQ "ld across a granule: result untagged", s0, 0
    yhir    s0, a4
    CHECK_EQ "ld across a granule: result metadata zero", s0, 0
    lw      a4, 0x79e(s2)
    srli    t2, s3, 48
    CHECK_RR "lw across a granule: value", a4, t2
    lhu     a4, 0x7af(s2)
    srli    t2, s3, 56
    li      t3, DDR_SCRATCH & 0xff
    slli    t3, t3, 8
    or      t2, t2, t3
    CHECK_RR "lhu across a granule: value", a4, t2
    CHECK_TAG "loads keep the tags: granule 0", 1, 0x780
    CHECK_TAG "loads keep the tags: granule 1", 1, 0x790
    CHECK_TAG "loads keep the tags: granule 2", 1, 0x7a0
    CHECK_TAG "loads keep the tags: granule 3", 1, 0x7b0
    // A load across a page.
    FILL    0xe0, s4
    ld      a4, 0xfc(s4)
    srli    t2, s3, 32
    li      t3, DDR_SCRATCH << 32
    or      t2, t2, t3
    CHECK_RR "ld across a page: value", a4, t2

    // The authority covers every byte: an access whose last bytes leave the
    // bounds [MA_BASE + 0x680, +0x20) is refused, with its address.
    MKCAP   a6, MA_BASE + 0x680, 0x20
    FILL    0x680
    yaddi   t4, a6, 0x1c
    FAULT_CASE "ld leaving the bounds", CAUSE_CHERI_LOAD, ld a3, 0x1c(a6)
    FAULT_CASE "sd leaving the bounds", CAUSE_CHERI_STORE, sd a3, 0x1c(a6)
    yaddi   t4, a6, 0x1e
    FAULT_CASE "sw leaving the bounds", CAUSE_CHERI_STORE, sw a3, 0x1e(a6)
    yaddi   t4, a6, -2
    FAULT_CASE "lw entering the bounds", CAUSE_CHERI_LOAD, lw a3, -2(a6)
    FAULT_CASE "sw entering the bounds", CAUSE_CHERI_STORE, sw a3, -2(a6)
    CHECK_TAG "refused stores write nothing: granule 1", 1, 0x690
    CHECK_TAG "refused stores write nothing: granule 0", 1, 0x680
    li      t2, PERM_W
    ypermc  a7, s2, t2
    yaddi   t4, a7, 0x68c
    FAULT_CASE "sd without W", CAUSE_CHERI_STORE, sd a3, 0x68c(a7)
    CHECK_TAG "sd without W writes nothing", 1, 0x680
    li      t2, PERM_R
    ypermc  a7, s2, t2
    FAULT_CASE "ld without R", CAUSE_CHERI_LOAD, ld a3, 0x68c(a7)
    TRAP_ARM 1f
    ld      a3, 0x14(a6)
1:  CHECK_NO_TRAP "ld inside the bounds"

    // A misaligned capability-width access is an access fault, never
    // emulated.
    FILL    0x7c0
    yaddi   t4, s2, 0x7c1
    FAULT_CASE "ly at byte 1", CAUSE_LOAD_ACCESS, ly a3, 0x7c1(s2)
    FAULT_CASE "sy at byte 1", CAUSE_STORE_ACCESS, sy s1, 0x7c1(s2)
    yaddi   t4, s2, 0x7c4
    FAULT_CASE "ly at byte 4", CAUSE_LOAD_ACCESS, ly a3, 0x7c4(s2)
    FAULT_CASE "sy at byte 4", CAUSE_STORE_ACCESS, sy s1, 0x7c4(s2)
    yaddi   t4, s2, 0x7cf
    FAULT_CASE "ly at byte 15", CAUSE_LOAD_ACCESS, ly a3, 0x7cf(s2)
    yaddi   a6, s2, 0x7d4
    ymv     t4, a6
    FAULT_CASE "lr.y at byte 4", CAUSE_LOAD_ACCESS, lr.y a3, (a6)
    FAULT_CASE "sc.y at byte 4", CAUSE_STORE_ACCESS, sc.y a4, s1, (a6)
    FAULT_CASE "amoswap.y at byte 4", CAUSE_STORE_ACCESS, amoswap.y a3, s1, (a6)
    CHECK_TAG "misaligned capability stores write nothing: granule 0", 1, 0x7c0
    CHECK_TAG "misaligned capability stores write nothing: granule 1", 1, 0x7d0
    ld      a4, 0x7c8(s2)
    CHECK_RR "misaligned capability stores write nothing: data", a4, s3
    // The capability check comes first.
    li      t2, PERM_R
    ypermc  a6, s2, t2
    yaddi   t4, a6, 0x7c4
    FAULT_CASE "ly at byte 4 without R", CAUSE_CHERI_LOAD, ly a3, 0x7c4(a6)
    li      t2, PERM_W
    ypermc  a6, s2, t2
    yaddi   t4, a6, 0x7c4
    FAULT_CASE "sy at byte 4 without W", CAUSE_CHERI_STORE, sy s1, 0x7c4(a6)
    CHECK_EQ "traps taken", s11, 17
    TEST_END
