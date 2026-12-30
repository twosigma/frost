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

// Integer-pointer-mode loads and stores are authorised by ddc: bounds,
// permissions, tag and seal of ddc; the address comes from rs1 alone (whatever
// rs1 holds); rs1 = x0 is legal; causes 33 and 34 with the address in mtval.
#include "rvy_test.h"

.macro DDC_FAULT name, ddcreg, cause, insn:vararg
    WITH_DDC \ddcreg, \insn
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    lla     t5, 950b
    CHECK_RR "\name: mepc", s10, t5
.endm
.macro DDC_OK name, ddcreg, insn:vararg
    WITH_DDC \ddcreg, \insn
    CHECK_NO_TRAP "\name"
.endm

    TEST_BEGIN "h_ddc_int: integer-pointer-mode loads and stores under ddc"

    MKCAP   s1, DDR_SCRATCH, 0x100          // a narrow ddc
    li      s2, DDR_SCRATCH                 // integer base address
    li      t3, 0x1122334455667788
    sd      t3, 0(s2)
    sd      t3, 0xf8(s2)

    // Inside the bounds.
    li      a3, 0
    DDC_OK  "ld inside", s1, ld a3, 0(s2)
    CHECK_EQ "ld inside: value", a3, 0x1122334455667788
    DDC_OK  "ld last doubleword", s1, ld a3, 0xf8(s2)
    DDC_OK  "lbu last byte", s1, lbu a3, 0xff(s2)
    CHECK_EQ "lbu last byte: value", a3, 0x11
    li      a4, 0x55
    DDC_OK  "sb inside", s1, sb a4, 1(s2)
    ld      a3, 0(s2)
    CHECK_EQ "sb inside: memory", a3, 0x1122334455665588
    // Outside.
    addi    t4, s2, 0x100
    DDC_FAULT "ld at the top", s1, CAUSE_CHERI_LOAD, ld a3, 0x100(s2)
    DDC_FAULT "sd at the top", s1, CAUSE_CHERI_STORE, sd a3, 0x100(s2)
    DDC_FAULT "lbu at the top", s1, CAUSE_CHERI_LOAD, lbu a3, 0x100(s2)
    addi    t4, s2, 0xfc
    DDC_FAULT "ld straddling the top", s1, CAUSE_CHERI_LOAD, ld a3, 0xfc(s2)
    DDC_FAULT "sd straddling the top", s1, CAUSE_CHERI_STORE, sd a3, 0xfc(s2)
    addi    t4, s2, -1
    DDC_FAULT "lb below the base", s1, CAUSE_CHERI_LOAD, lb a3, -1(s2)
    DDC_FAULT "sb below the base", s1, CAUSE_CHERI_STORE, sb a3, -1(s2)
    li      a3, 0x5a5a
    addi    t4, s2, 0x100
    DDC_FAULT "faulting ld", s1, CAUSE_CHERI_LOAD, ld a3, 0x100(s2)
    CHECK_EQ "faulting ld: rd unchanged", a3, 0x5a5a

    // What rs1 holds besides its address does not matter.
    CAPAT   a5, DDR_SCRATCH                 // a tagged root capability in rs1
    addi    t4, s2, 0x100
    DDC_FAULT "rs1 is a root capability, address outside ddc", s1, CAUSE_CHERI_LOAD, ld a3, 0x100(a5)
    li      t2, PERM_R | PERM_W
    ypermc  a5, s1, t2                      // rs1 without R and W, inside ddc
    DDC_OK  "rs1 is a capability without R: ddc authorises", s1, ld a3, 0(a5)
    yhir    t2, s1
    yhiw    a5, s1, t2                      // untagged rs1
    DDC_OK  "rs1 untagged", s1, ld a3, 0(a5)

    // The state of ddc.
    mv      t4, s2
    yhir    t2, s1
    yhiw    a6, s1, t2
    DDC_FAULT "ddc untagged: load", a6, CAUSE_CHERI_LOAD, ld a3, 0(s2)
    DDC_FAULT "ddc untagged: store", a6, CAUSE_CHERI_STORE, sd a3, 0(s2)
    yseale  a6, s1
    DDC_FAULT "ddc sealed: load", a6, CAUSE_CHERI_LOAD, lw a3, 0(s2)
    DDC_FAULT "ddc sealed: store", a6, CAUSE_CHERI_STORE, sw a3, 0(s2)
    DDC_FAULT "ddc null: load", zero, CAUSE_CHERI_LOAD, lh a3, 0(s2)
    DDC_FAULT "ddc null: store", zero, CAUSE_CHERI_STORE, sh a3, 0(s2)
    li      t2, PERM_R
    ypermc  a6, s1, t2
    DDC_FAULT "ddc without R: load", a6, CAUSE_CHERI_LOAD, ld a3, 0(s2)
    DDC_OK  "ddc without R: store", a6, sd a4, 8(s2)
    li      t2, PERM_W
    ypermc  a6, s1, t2
    DDC_FAULT "ddc without W: store", a6, CAUSE_CHERI_STORE, sd a3, 0(s2)
    DDC_OK  "ddc without W: load", a6, ld a3, 8(s2)
    CHECK_EQ "ddc without W: loaded value", a3, 0x55
    li      t2, PERM_X | PERM_C
    ypermc  a6, s1, t2
    DDC_OK  "ddc without X and C: load", a6, ld a3, 8(s2)
    li      t2, 1 << 28
    yhir    t3, s1
    or      t3, t3, t2
    yhiw    a6, s1, t3
    DDC_FAULT "ddc malformed: load", a6, CAUSE_CHERI_LOAD, ld a3, 0(s2)

    // rs1 = x0 is legal in integer pointer mode.
    TRAP_ARM 1f
    lwu     a3, 0(zero)
1:  CHECK_NO_TRAP "lwu a3, 0(x0) under the root ddc"
    lla     t2, _start
    lwu     a4, 0(t2)
    CHECK_RR "lwu a3, 0(x0): the word at address 0", a3, a4
    li      t4, 0
    DDC_FAULT "lwu a3, 0(x0) under a narrow ddc", s1, CAUSE_CHERI_LOAD, lwu a3, 0(zero)
    li      t4, 8
    DDC_FAULT "sd a3, 8(x0) under a narrow ddc", s1, CAUSE_CHERI_STORE, sd a3, 8(zero)

    // An integer store clears the tag of the capability it lands in.
    sy      s1, 0x40(s2)
    ly      a3, 0x40(s2)
    ytagr   s0, a3
    CHECK_EQ "sy and ly under the root ddc: tag", s0, 1
    sb      zero, 0x4f(s2)
    ly      a3, 0x40(s2)
    ytagr   s0, a3
    CHECK_EQ "integer-pointer-mode sb clears the tag", s0, 0
    CHECK_EQ "traps", s11, 20
    TEST_END
