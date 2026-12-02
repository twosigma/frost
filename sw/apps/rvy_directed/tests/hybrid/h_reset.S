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

// Reset state of the hybrid build: integer pointer mode, the Y enable bits
// zero, ddc and the code capabilities holding the root with the pointer-mode
// bit set (integer pointer mode). FROST resets ddc to the Root RW capability,
// which on RV64Y is the one Infinite capability.
#include "rvy_test.h"
    TEST_BEGIN "h_reset: hybrid reset state"

    // Integer pointer mode: AUIPC writes an integer.
    auipc   a3, 0
    ytagr   s0, a3
    CHECK_EQ "auipc result has no tag: integer pointer mode", s0, 0
    yhir    s0, a3
    CHECK_EQ "auipc result has no metadata", s0, 0
    csrr    a3, CSR_MENVCFG
    CHECK_EQ "menvcfg is 0 (Y = 0)", a3, 0
    csrr    a3, CSR_SENVCFG
    CHECK_EQ "senvcfg is 0 (Y = 0)", a3, 0
    csrr    a3, CSR_MISA
    srli    a3, a3, 24
    andi    a3, a3, 1
    CHECK_EQ "misa.Y", a3, 1

    // ddc (gp holds it as read at entry): the root, address 0.
    ytagr   s0, gp
    CHECK_EQ "ddc tag", s0, 1
    yhir    s0, gp
    CHECK_EQ "ddc metadata: root with P = 1", s0, META_ROOT_I
    CHECK_EQ "ddc address", gp, 0
    ybaser  s0, gp
    CHECK_EQ "ddc base", s0, 0
    ylenr   s0, gp
    CHECK_EQ "ddc length saturates", s0, -1
    ypermr  s0, gp
    CHECK_EQ "ddc permissions: all", s0, PERM_ROOT
    ytyper  s0, gp
    CHECK_EQ "ddc unsealed", s0, 0
    // At least the Root RW (Root Data) set: R, W, C, LM.
    ypermr  s0, gp
    li      t2, PERM_R | PERM_W | PERM_C | PERM_LM
    and     s0, s0, t2
    CHECK_RR "ddc grants R, W, C and LM", s0, t2

    // The code capabilities, read at YLEN in capability mode.
    CAP_ON
    auipc   a3, 0
    csrr    a4, CSR_MEPC
    csrr    a5, CSR_STVEC
    csrr    a6, CSR_SEPC
    csrr    a7, CSR_MTVEC
    csrr    s1, CSR_MSCRATCH
    csrr    s2, CSR_SSCRATCH
    CAP_OFF
    yhir    s0, a3
    CHECK_EQ "PCC is the root (after the switch P = 0)", s0, META_ROOT_Y
    ytagr   s0, a3
    CHECK_EQ "PCC tag", s0, 1
    yhir    s0, a4
    CHECK_EQ "mepc metadata: root with P = 1", s0, META_ROOT_I
    ytagr   s0, a4
    CHECK_EQ "mepc tag", s0, 1
    yhir    s0, a5
    CHECK_EQ "stvec metadata: root with P = 1", s0, META_ROOT_I
    ytagr   s0, a5
    CHECK_EQ "stvec tag", s0, 1
    yhir    s0, a6
    CHECK_EQ "sepc metadata: root with P = 1", s0, META_ROOT_I
    ytagr   s0, a6
    CHECK_EQ "sepc tag", s0, 1
    // mtvec was written by the harness in integer pointer mode: address only.
    yhir    s0, a7
    CHECK_EQ "mtvec metadata: root with P = 1", s0, META_ROOT_I
    ytagr   s0, a7
    CHECK_EQ "mtvec tag", s0, 1
    ytagr   s0, s1
    CHECK_EQ "mscratch tag", s0, 0
    ytagr   s0, s2
    CHECK_EQ "sscratch tag", s0, 0
    csrr    a3, CSR_MTIDC
    ytagr   s0, a3
    CHECK_EQ "mtidc tag", s0, 0
    // Registers nothing has written since reset.
    ytagr   s0, s3
    CHECK_EQ "s3 tag", s0, 0
    yhir    s0, s3
    CHECK_EQ "s3 metadata", s0, 0
    ytagr   s0, t6
    CHECK_EQ "t6 tag", s0, 0
    // The reset state runs plain RV64 code: an integer load and store with
    // no capability in sight.
    lla     t2, word
    li      t3, 0x1234
    sd      t3, 0(t2)
    ld      a3, 0(t2)
    CHECK_EQ "integer store and load through ddc", a3, 0x1234
    TEST_END
    .bss
    .balign 16
word: .zero 16
