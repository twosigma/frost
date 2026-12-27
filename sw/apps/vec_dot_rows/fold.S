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

// Tile eight successive 32-sample blocks. Each reduction tree adds the
// four-byte dot products within every block at once. v0 through v3 hold
// the scaled partial sums for the complete group of output rows.
    .text

// Split each adjacent pair of 32-bit integers out of a 64-bit
// element. A 32-bit add avoids overflow for extreme Q8 pairs.
    .macro combine len, group
    vsetvli zero, \len, e32, \group, ta, ma
    vnsrl.wi v16, v24, 0
    vnsrl.wx v20, v24, t5
    vadd.vv v24, v16, v20
    .endm

// Each group holds one row across up to eight blocks. v8..v15
// contains the same Q8 input for every row. Q4 uses separate
// contiguous halves so one packed dot can update the other.
    .macro stripe bits, r
    .if \bits == 4
    vsetvli zero, t2, e8, m4, ta, ma
    vle8.v  v16, (a3)
    vsra.vi v20, v16, 4
    vand.vi v16, v16, 15
    vadd.vi v16, v16, -8
    vsetvli zero, t4, e32, m4, ta, ma
    vmv.v.i v24, 0
    .insn r 0x57, 2, 0x59, x24, x8, x16
    .insn r 0x57, 2, 0x59, x24, x12, x20
    .else
    srli    t6, t2, 2
    vsetvli zero, t6, e32, m8, ta, ma
    vle32.v v16, (a3)
    vmv.v.i v24, 0
    .insn r 0x57, 2, 0x59, x24, x8, x16
    combine t4, m4
    .endif
    add     a3, a3, t2
    vsetvli zero, t1, e16, mf2, ta, ma
    vle16.v v28, (t0)
    vle16.v v29, (a5)
    add     t0, t0, t3
    combine t3, m2
    combine t1, m1
    vsetvli zero, t1, e16, mf2, ta, ma
    vfwmul.vv v30, v28, v29
    // A short final group must retain the earlier scaled partials.
    vsetvli zero, t1, e32, m1, tu, ma
    vfcvt.f.x.v v24, v24
    vfmacc.vv v\r, v24, v30
    .endm

    .macro finish r
    vfredusum.vs v16, v\r, v17
    vfmv.f.s ft0, v16
    fsw     ft0, 4*\r(a1)
    .endm

// a0 columns, a1 output, a3 weight group, a4 activation and
// a6 rows (1, 2 or 4). t0 and a5 walk the two scale arrays.
// t1 is the number of blocks left in this group. t2 is the
// number of encoded bytes in one row of that group.
    .macro kernel name, bits
    .p2align 4
    .globl \name
    .type \name,@function
\name:
    mul     t0, a6, a0
    .if \bits == 4
    srli    t0, t0, 1
    .endif
    add     t0, t0, a3
    add     a5, a4, a0
    srli    a2, a0, 5
    li      t5, 32
    vsetivli zero, 8, e32, m1, ta, ma
    .irp r,0,1,2,3
    vmv.v.i v\r, 0
    .endr
.Ltile\@:
    li      t1, 8
    bgeu    a2, t1, 1f
    mv      t1, a2
1:
    slli    t3, t1, 1
    slli    t4, t1, 2
    .if \bits == 4
    slli    t2, t1, 4
    vsetvli zero, t2, e8, m4, ta, ma
    vle8.v  v8, (a4)
    add     a4, a4, t2
    vle8.v  v12, (a4)
    .else
    slli    t2, t1, 5
    srli    t6, t2, 2
    vsetvli zero, t6, e32, m8, ta, ma
    vle32.v v8, (a4)
    .endif
    add     a4, a4, t2
    .irp r,0,1,2,3
    stripe  \bits, \r
    .if (\r == 0) || (\r == 1)
    li      t6, \r+1
    beq     a6, t6, .Lnext\@
    .endif
    .endr
.Lnext\@:
    add     a5, a5, t3
    sub     a2, a2, t1
    bnez    a2, .Ltile\@
    vsetivli zero, 8, e32, m1, ta, ma
    vmv.v.i v17, 0
    .irp r,0,1,2,3
    finish  \r
    .if (\r == 0) || (\r == 1)
    li      t6, \r+1
    beq     a6, t6, .Lret\@
    .endif
    .endr
.Lret\@:
    ret
    .size \name, .-\name
    .endm

    kernel fold4, 4
    kernel fold8, 8
