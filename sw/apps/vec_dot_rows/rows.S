//    Copyright 2026 Two Sigma Open Source, LLC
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

// Each 32-bit element holds the partial sum of one output row. Interleave
// two dot chains. The scale is common to both halves of a block, so each
// pair of subtotals needs just one addition before conversion. v0 holds
// the FP32 group throughout. v8..15 and v16..23 alternate weight buffers.
    .text
    .macro read_word reg
    vle32.v v\reg, (a3)
    add     a3, a3, a2
    .endm

    .macro refill bits, bank
    bne     a2, t6, 1f
    .if \bits == 4
    vl4re32.v v\bank, (a3)
    .else
    vl8re32.v v\bank, (a3)
    .endif
    addi    a3, a3, 32*\bits
    j       2f
1:
    .if \bank == 8
    read_word 8
    read_word 9
    read_word 10
    read_word 11
    .if \bits == 8
    read_word 12
    read_word 13
    read_word 14
    read_word 15
    .endif
    .else
    read_word 16
    read_word 17
    read_word 18
    read_word 19
    .if \bits == 8
    read_word 20
    read_word 21
    read_word 22
    read_word 23
    .endif
    .endif
2:
    .endm

// .insn uses xN to name vector register N (Zvdot4a8i vdot4a.vx).
    .macro prod dst, w, off
    lw      t0, \off(a4)
    .insn r 0x57, 6, 0x59, x\dst, t0, x\w
    .endm

    .macro block bits, bank, next, done
    addi    a0, a0, -1
    flh     ft0, 0(a5)
    addi    a5, a5, 2
    beqz    a0, 3f
    refill  \bits, \next
3:
    vsetvli zero, a6, e16, mf2, ta, ma
    vle16.v v4, (t4)
    add     t4, t4, t5
    .if \bits == 4
    // All four source registers have the same live prefix. The unpack
    // may also touch their tails. Only the prefixes enter the dots.
    vsetvli t0, zero, e8, m4, ta, ma
    vand.vi v24, v\bank, 15
    vsra.vi v\bank, v\bank, 4
    vadd.vi v24, v24, -8
    .endif
    vsetvli zero, a6, e32, m1, ta, ma
    vmv.v.i v1, 0
    vmv.v.i v2, 0
    .if \bits == 4
    prod    1, 24, 0
    prod    2, 25, 4
    prod    1, 26, 8
    prod    2, 27, 12
    .if \bank == 8
    prod    1, 8, 16
    prod    2, 9, 20
    prod    1, 10, 24
    prod    2, 11, 28
    .else
    prod    1, 16, 16
    prod    2, 17, 20
    prod    1, 18, 24
    prod    2, 19, 28
    .endif
    .elseif \bank == 8
    prod    1, 8, 0
    prod    2, 9, 4
    prod    1, 10, 8
    prod    2, 11, 12
    prod    1, 12, 16
    prod    2, 13, 20
    prod    1, 14, 24
    prod    2, 15, 28
    .else
    prod    1, 16, 0
    prod    2, 17, 4
    prod    1, 18, 8
    prod    2, 19, 12
    prod    1, 20, 16
    prod    2, 21, 20
    prod    1, 22, 24
    prod    2, 23, 28
    .endif
    addi    a4, a4, 32
    vsetvli zero, a6, e16, mf2, ta, ma
    vfwmul.vf v5, v4, ft0
    vsetvli zero, a6, e32, m1, ta, ma
    vadd.vv v1, v1, v2
    vfcvt.f.x.v v1, v1
    vfmacc.vv v0, v1, v5
    beqz    a0, \done
    .endm

    .macro rows name, bits
    .p2align 4
    .globl \name
    .type \name, @function
\name:
    csrr    t6, vlenb
    slli    t5, a6, 1
    slli    a2, a6, 2
    add     a5, a4, a0
    mul     t4, a0, a6
    .if \bits == 4
    srli    t4, t4, 1
    .endif
    add     t4, t4, a3
    srli    a0, a0, 5
    vsetvli zero, a6, e32, m1, ta, ma
    vmv.v.i v0, 0
    refill \bits, 8
.Lpair\@:
    block \bits, 8, 16, .Ldone\@
    block \bits, 16, 8, .Ldone\@
    j .Lpair\@
.Ldone\@:
    vse32.v v0, (a1)
    ret
    .size \name, .-\name
    .endm

    rows rows4, 4
    rows rows8, 8
