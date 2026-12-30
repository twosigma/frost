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

// All entry points require n > 0 and n % 32 == 0. The stream kernel
// takes one or more 32-row tiles. The others require nc == 32.
// MV takes one input. mm4 and mm8 require nr == 4 and bs == 32 floats.
// There is no tail. a3 addresses weight panels followed by FP16 scales.
// See q4_kernels.h for the tile and stream layouts.
// The aligned input words at a4 are interleaved by input row, followed
// by all FP16 input scales, also interleaved. For dot4_group, each
// block instead starts with the four scales. It takes nr == 4 and an
// output stride of bs >= 32 floats. Both layouts use 34 bytes
// per Q8 block. Q4 weights use 18 bytes per block.
    .text

    .macro dot d, w, x
    .insn r 0x57, 6, 0x59, x\d, \x, x\w
    .endm

    .macro load8 reg
    vsetvli t0, zero, e32, m8, ta, ma
    vle32.v \reg, (a3)
    add     a3, a3, t4
    .endm

// VLEN 512 MV. v0 holds 32 FP32 outputs, v2 the integer sums, v4 the
// current weight scales and v6 the scale products. The other three
// eight-register banks allow a refill while the dots consume this block.
    .macro word w, p, us=0
    lw      t0, 4*\p(a5)
    .if \us
    .insn r 0x57, 6, 0x5d, x2, t0, x\w
    .else
    dot     2, \w, t0
    .endif
    .endm

    .macro four bank, p
    .if \bank == 8
    word    8, \p
    word    10, (\p+1)
    word    12, (\p+2)
    word    14, (\p+3)
    .elseif \bank == 16
    word    16, \p
    word    18, (\p+1)
    word    20, (\p+2)
    word    22, (\p+3)
    .else
    word    24, \p
    word    26, (\p+1)
    word    28, (\p+2)
    word    30, (\p+3)
    .endif
    .endm

// The Q4 matrix-vector paths require an 8-byte aligned input at a5.
// The unsigned low nibbles have an 8 offset. Seed the dot with
// -8 * sum(x[0..15]). Flip the sign bit to make each byte nonnegative,
// sum in four 16-bit lanes, then sum those lanes and remove 16 * 128.
// Even the largest sum (16 * 255) fits without a carry between lanes.
    .macro low_bias
    ld      t0, 0(a5)
    ld      t1, 8(a5)
    xor     t0, t0, a2
    xor     t1, t1, a2
    srli    t2, t0, 8
    srli    t3, t1, 8
    and     t0, t0, a4
    and     t1, t1, a4
    and     t2, t2, a4
    and     t3, t3, a4
    add     t0, t0, t1
    add     t2, t2, t3
    add     t0, t0, t2
    mul     t0, t0, a6
    srli    t0, t0, 48
    addi    t0, t0, -2048
    neg     a7, t0
    slli    a7, a7, 3
    .endm

// In Q4, bank a has all 512 bytes and v24 takes the low nibbles.
// In Q8, a and b hold 512 bytes each. c receives the next first half,
// then a receives the next second half once its four dots have issued.
// With stream set, s2 counts the remaining outputs. Advance into
// another tile only if its first weight bank exists.
    .macro block bits, a, b, c, done, stream
    flh     ft0, 0(t5)
    addi    t5, t5, 2
    addi    a0, a0, -1
    vsetvli t0, zero, e16, m1, ta, ma
    vle16.v v4, (t6)
    addi    t6, t6, 64
    .if \stream
    bnez    a0, 3f
    addi    s2, s2, -32
    beqz    s2, 1f
3:
    .else
    beqz    a0, 1f
    .endif
    load8   v\c
1:
    .if \bits == 4
    low_bias
    vsetvli t0, zero, e32, m2, ta, ma
    vmv.v.x v2, a7
    vsetvli t0, zero, e8, m8, ta, ma
    vand.vi v24, v\a, 15
    vsra.vi v\a, v\a, 4
    vsetvli t0, zero, e32, m2, ta, ma
    four    \a, 4
    word    24, 0, 1
    word    26, 1, 1
    word    28, 2, 1
    word    30, 3, 1
    .else
    vsetvli t0, zero, e32, m2, ta, ma
    vmv.v.i v2, 0
    four    \a, 0
    beqz    a0, 2f
    load8   v\a
    vsetvli t0, zero, e32, m2, ta, ma
2:  four    \b, 4
    .endif
    addi    a5, a5, 32
    vsetvli zero, zero, e16, m1, ta, ma
    vfwmul.vf v6, v4, ft0
    vsetvli zero, zero, e32, m2, ta, ma
    vfcvt.f.x.v v2, v2
    vfmacc.vv v0, v2, v6
    .if \stream
    bnez    a0, 4f
    vse32.v v0, (a1)
    beqz    s2, \done
    addi    a1, a1, 128
    mv      a0, s0
    mv      a5, s1
    slli    t5, a0, 5
    add     t5, t5, a5
    vmv.v.i v0, 0
4:
    .else
    beqz    a0, \done
    .endif
    .endm

    .macro mv512 name, bits, stream=0
    .p2align 4
    .globl \name
    .type \name, @function
\name:
    .if \stream
    addi    sp, sp, -32
    sd      s0, 0(sp)
    sd      s1, 8(sp)
    sd      s2, 16(sp)
    .endif
    srli    a0, a0, 5
    .if \stream
    mv      s0, a0
    mv      s1, a4
    mv      s2, a6
    .endif
    mv      a5, a4
    slli    t5, a0, 5
    add     t5, t5, a4
    li      t4, 512
    li      t6, 128*\bits
    mul     t6, t6, a0
    .if \stream
    srli    t0, a6, 5
    mul     t6, t6, t0
    .endif
    add     t6, t6, a3
    load8   v8
    .if \bits == 8
    load8   v16
    .else
    li      a2, 0x8080808080808080
    li      a4, 0x00ff00ff00ff00ff
    li      a6, 0x0001000100010001
    .endif
    vsetvli t0, zero, e32, m2, ta, ma
    vmv.v.i v0, 0
.Lrotate\@:
    .if \bits == 4
    block   4, 8, 0, 16, .Ldone\@, \stream
    block   4, 16, 0, 8, .Ldone\@, \stream
    .else
    block   8, 8, 16, 24, .Ldone\@, \stream
    block   8, 24, 8, 16, .Ldone\@, \stream
    block   8, 16, 24, 8, .Ldone\@, \stream
    .endif
    j       .Lrotate\@
.Ldone\@:
    .if \stream
    ld      s0, 0(sp)
    ld      s1, 8(sp)
    ld      s2, 16(sp)
    addi    sp, sp, 32
    .else
    vse32.v v0, (a1)
    .endif
    ret
    .size \name, .-\name
    .endm

    mv512 mv4_512, 4
    mv512 mv8_512, 8

    .pushsection .text.mv4_stream_512, "ax", @progbits
    mv512 mv4_stream_512, 4, 1
    .popsection

    .macro issue n, w, p, header=0
    lw      t0, \header+4*\n*\p(a5)
    .if \n == 4
    lw      t1, \header+4*\n*\p+4(a5)
    lw      t2, \header+4*\n*\p+8(a5)
    lw      t3, \header+4*\n*\p+12(a5)
    .endif
    dot     8, \w, t0
    .if \n == 4
    dot     10, \w, t1
    dot     12, \w, t2
    dot     14, \w, t3
    .endif
    .endm

// At VLEN 256 a pair of Q8 panels fills eight registers. Ping-pong
// through four such pairs, loading the first two of the next block
// before scaling. v0, v4, v8 and v12 each cover 32 results or scales.
    .p2align 4
    .globl mv8_256
    .type mv8_256, @function
mv8_256:
    srli    a0, a0, 5
    mv      a5, a4
    slli    t5, a0, 5
    add     t5, t5, a4
    slli    t6, a0, 10
    add     t6, t6, a3
    li      t4, 256
    load8   v16
    load8   v24
    vsetvli t0, zero, e32, m4, ta, ma
    vmv.v.i v0, 0
.Lpair:
    vmv.v.i v8, 0
    flh     ft0, 0(t5)
    addi    t5, t5, 2
    issue   1, 16, 0
    issue   1, 20, 1
    load8   v16
    vsetvli t0, zero, e32, m4, ta, ma
    issue   1, 24, 2
    issue   1, 28, 3
    load8   v24
    vsetvli t0, zero, e32, m4, ta, ma
    issue   1, 16, 4
    issue   1, 20, 5
    addi    a0, a0, -1
    vsetvli zero, zero, e16, m2, ta, ma
    vle16.v v12, (t6)
    addi    t6, t6, 64
    vsetvli zero, zero, e32, m4, ta, ma
    issue   1, 24, 6
    issue   1, 28, 7
    addi    a5, a5, 32
    beqz    a0, .Lscale
    load8   v16
    load8   v24
.Lscale:
    vsetvli t0, zero, e16, m2, ta, ma
    vfwmul.vf v4, v12, ft0
    vsetvli zero, zero, e32, m4, ta, ma
    vfcvt.f.x.v v8, v8
    vfmacc.vv v0, v8, v4
    bnez    a0, .Lpair
    vse32.v v0, (a1)
    ret
    .size mv8_256, .-mv8_256

// Four inputs share the weight loads. In each half a word at the same
// column in the four inputs updates v8, v10, v12 and v14. The scales
// and header size distinguish the two activation layouts.
    .macro first_dots bits, scales, header
    vmv.v.i v8, 0
    flh     ft0, 0(\scales)
    flh     ft1, 2(\scales)
    flh     ft2, 4(\scales)
    flh     ft3, 6(\scales)
    .if \bits == 4
    vsetvli t0, zero, e8, m8, ta, ma
    vand.vi v24, v16, 15
    vsra.vi v16, v16, 4
    vadd.vi v24, v24, -8
    .endif
    vsetvli t0, zero, e32, m2, ta, ma
    .if \bits == 4
    issue   4, 16, 4, \header
    issue   4, 18, 5, \header
    issue   4, 20, 6, \header
    issue   4, 22, 7, \header
    .else
    issue   4, 16, 0, \header
    issue   4, 18, 1, \header
    issue   4, 20, 2, \header
    issue   4, 22, 3, \header
    .endif
    .endm

    .macro last_dots bits, header
    vsetvli zero, zero, e32, m2, ta, ma
    .if \bits == 4
    issue   4, 24, 0, \header
    issue   4, 26, 1, \header
    issue   4, 28, 2, \header
    issue   4, 30, 3, \header
    .else
    issue   4, 24, 4, \header
    issue   4, 26, 5, \header
    issue   4, 28, 6, \header
    issue   4, 30, 7, \header
    .endif
    .endm

    .macro four_scales
    vsetvli zero, zero, e16, m1, ta, ma
    vfwmul.vf v24, v16, ft0
    vfwmul.vf v26, v16, ft1
    vfwmul.vf v28, v16, ft2
    vfwmul.vf v30, v16, ft3
    .endm

    .macro four_sums
    vsetvli t0, zero, e32, m2, ta, ma
    vfcvt.f.x.v v8, v8
    vfcvt.f.x.v v10, v10
    vfcvt.f.x.v v12, v12
    vfcvt.f.x.v v14, v14
    vfmacc.vv v0, v8, v24
    vfmacc.vv v2, v10, v26
    vfmacc.vv v4, v12, v28
    vfmacc.vv v6, v14, v30
    .endm

// Four activation rows, 16 outputs per tile at VLEN 256 and 32 at 512.
// a2 = outputs per tile, t4 = bytes in eight registers. v0..7 hold FP
// results and v8..15 hold four integer sums. After the first 16 dots,
// v16..23 are free. Read weight scales into v16 during the other 16
// dots. Then use v24..31 for scale products and reload v16..23 before
// conversion and accumulation. No extra load on the last block.
    .macro mm name, bits
    .p2align 4
    .globl \name
    .type \name, @function
\name:
    csrr    t4, vlenb
    slli    t4, t4, 3
    srli    a0, a0, 5
.Ltile\@:
    slli    t5, a0, 7
    add     t5, t5, a4
    mv      a5, a4
    mv      a7, a0
    vsetvli a2, zero, e32, m2, ta, ma
    li      t0, 4*\bits
    mul     t6, a2, a0
    mul     t6, t6, t0
    add     t6, t6, a3
    load8   v16
    vmv.v.i v0, 0
.Lnext\@:
    .if \bits == 8
    load8   v24
    .else
    vsetvli t0, zero, e32, m8, ta, ma
    .endif
    first_dots \bits, t5, 0
    addi    a7, a7, -1
    vsetvli zero, zero, e16, m1, ta, ma
    vle16.v v16, (t6)
    slli    t0, a2, 1
    add     t6, t6, t0
    last_dots \bits, 0
    addi    a5, a5, 128
    addi    t5, t5, 8
    four_scales
    vsetvli t0, zero, e32, m8, ta, ma
    beqz    a7, .Lfinish\@
    vle32.v v16, (a3)
    add     a3, a3, t4
.Lfinish\@:
    // The 16-output tile uses one long FP stream with rolling reads.
    // At 512 bits shorter groups issue sooner between register refills.
    li      t0, 32
    beq     a2, t0, .Lwide\@
    vfcvt.f.x.v v8, v8
    vfmacc.vv v0, v8, v24
    bnez    a7, .Lnext\@
    j       .Lstore\@
.Lwide\@:
    four_sums
    bnez    a7, .Lnext\@
.Lstore\@:
    vsetvli t0, zero, e32, m2, ta, ma
    // bs is 32 floats even for a 16-output tile.
    vse32.v v0, (a1)
    addi    t0, a1, 128
    vse32.v v2, (t0)
    addi    t0, a1, 256
    vse32.v v4, (t0)
    addi    t0, a1, 384
    vse32.v v6, (t0)
    mv      a3, t6
    slli    t0, a2, 2
    add     a1, a1, t0
    sub     a6, a6, a2
    bnez    a6, .Ltile\@
    ret
    .size \name, .-\name
    .endm

    mm mm4, 4
    mm mm8, 8

// dot4_group keeps the same 32-row weight order at either width.
// At VLEN 256, load half of each 128-byte panel in two passes. At
// VLEN 512, eight registers hold all four panels of a block.
    .macro read_panels wide
    .if \wide
    vsetvli t0, zero, e32, m8, ta, ma
    vle32.v v16, (t4)
    addi    t4, t4, 512
    .else
    vsetvli t0, zero, e32, m2, ta, ma
    .irp w, 16, 18, 20, 22
    vle32.v v\w, (t4)
    addi    t4, t4, 128
    .endr
    .endif
    .endm

    .macro group wide
    li      a6, 2-\wide
.Lpanel\@:
    mv      t4, a3
    slli    t5, a0, 4
    add     t5, t5, a3
    .if !\wide
    li      t0, 2
    beq     a6, t0, .Lfirst\@
    addi    t4, t4, 64
    addi    t5, t5, 32
.Lfirst\@:
    .endif
    mv      a5, a4
    srli    a7, a0, 5
    read_panels \wide
    vsetvli t0, zero, e32, m8, ta, ma
    vmv.v.i v0, 0
.Lblock\@:
    vsetvli t0, zero, e32, m8, ta, ma
    first_dots 4, a5, 8
    addi    a7, a7, -1
    vsetvli zero, zero, e16, m1, ta, ma
    vle16.v v16, (t5)
    addi    t5, t5, 64
    last_dots 4, 8
    addi    a5, a5, 136
    four_scales
    beqz    a7, .Lfinish\@
    read_panels \wide
.Lfinish\@:
    .if \wide
    four_sums
    .else
    vsetvli t0, zero, e32, m8, ta, ma
    vfcvt.f.x.v v8, v8
    vfmacc.vv v0, v8, v24
    .endif
    bnez    a7, .Lblock\@
    vsetvli t0, zero, e32, m2, ta, ma
    mv      t1, a1
    .irp d, 0, 2, 4, 6
    vse32.v v\d, (t1)
    add     t1, t1, a2
    .endr
    .if !\wide
    addi    a1, a1, 64
    addi    a6, a6, -1
    bnez    a6, .Lpanel\@
    .endif
    ret
    .endm

    .section .text.dot4_group, "ax", @progbits
    .p2align 5
    .globl dot4_group
    .type dot4_group, @function
dot4_group:
    slli    a2, a2, 2
    csrr    t0, vlenb
    li      t1, 64
    beq     t0, t1, .Lwide_group
    group   0
.Lwide_group:
    group   1
    .size dot4_group, .-dot4_group
