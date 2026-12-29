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


// Ordinary RVV comparison. The K steps of A contain height consecutive
// rows. B supplies all eight columns as signed bytes, or two signed
// nibbles in one byte. Accumulate each output column in its own group.
// a0 advances through A. Restart B (a1) at a4 for every block of rows.
// a2 advances past each stored result. a5 is the end of B.
    .text
    .altmacro
    .macro start name
    .balign 64
    .global \name
    .type \name, @function
\name:
    .endm

    .macro finish name
    bltu a0, a4, \name
    ret
    .size \name, .-\name
    .endm

    .macro accumulate op, first, step, src
    lb t0, 0(a1)
    lb t1, 1(a1)
    lb t2, 2(a1)
    lb t3, 3(a1)
    \op v\first, t0, v\src
    lb t0, 4(a1)
    product \op, %(\first+\step), t1, \src
    lb t1, 5(a1)
    product \op, %(\first+2*\step), t2, \src
    lb t2, 6(a1)
    product \op, %(\first+3*\step), t3, \src
    lb t3, 7(a1)
    product \op, %(\first+4*\step), t0, \src
    product \op, %(\first+5*\step), t1, \src
    product \op, %(\first+6*\step), t2, \src
    product \op, %(\first+7*\step), t3, \src
    addi a1, a1, 8
    .endm

    .macro product op, dest, scalar, src
    \op v\dest, \scalar, v\src
    .endm

// Overflow of an int16 partial sum is possible even at K=2. Compare
// sign extension to e16 plus widening MAC against direct e32 MAC.
    .macro byte_loop name, groups, widen
    start \name
    mv a1, a4
    vsetvli t0, zero, e32, m8, ta, ma
    vmv.v.i v16, 0
    .if \groups == 2
    vmv.v.i v24, 0
    .endif
    .if \widen
      .if \groups == 2
      vsetvli t0, zero, e16, m1, ta, ma
      .else
      vsetvli t0, zero, e16, mf2, ta, ma
      .endif
    .else
      .if \groups == 2
      vsetvli t0, zero, e32, m2, ta, ma
      .else
      vsetvli t0, zero, e32, m1, ta, ma
      .endif
    .endif
1:
    // Overlap the second A load with the first scalar column updates.
    vle8.v v0, (a0)
    addi a0, a0, (VEC_VLEN*\groups/32)
    vle8.v v1, (a0)
    addi a0, a0, (VEC_VLEN*\groups/32)
    .if \widen
    vsext.vf2 v2, v0
    vsext.vf2 v4, v1
    accumulate vwmacc.vx, 16, \groups, 2
    accumulate vwmacc.vx, 16, \groups, 4
    .else
    vsext.vf4 v2, v0
    vsext.vf4 v4, v1
    accumulate vmacc.vx, 16, \groups, 2
    accumulate vmacc.vx, 16, \groups, 4
    .endif
    bltu a1, a5, 1b
    vsetvli t0, zero, e32, m8, ta, ma
    vse32.v v16, (a2)
    addi a2, a2, VEC_VLEN
    .if \groups == 2
    vse32.v v24, (a2)
    addi a2, a2, VEC_VLEN
    .endif
    finish \name
    .endm

    byte_loop widen1, 1, 1
    byte_loop widen2, 2, 1
    byte_loop word1, 1, 0
    byte_loop word2, 2, 0

// Signed nibbles give products in [-56, 64]. Start at -1 so even
// 512 copies of (-8)*(-8) fit. Restore the unit after sign extension.
    .macro nibble name, bytes, grouping, output
    start \name
    mv a1, a4
    vsetvli t0, zero, e16, m8, ta, ma
    vmv.v.i v16, -1
    vmv.v.i v24, -1
    vsetvli t0, zero, e8, \grouping, ta, ma
1:
    vle8.v v0, (a0)
    addi a0, a0, \bytes
    vsll.vi v1, v0, 4
    vsra.vi v0, v0, 4
    vsra.vi v1, v1, 4
    .irp col, 0,1,2,3,4,5,6,7
    lb t0, \col(a1)
    slli t1, t0, 60
    srai t0, t0, 4
    srai t1, t1, 60
    product vwmacc.vx, %(16+2*\col), t0, 0
    product vwmacc.vx, %(16+2*\col), t1, 1
    .endr
    addi a1, a1, 8
    bltu a1, a5, 1b
    vsetvli t0, zero, e32, \output, ta, ma
    .irp acc, 16,18,20,22,24,26,28,30
    vsext.vf2 v4, v\acc
    vadd.vi v4, v4, 1
    vse32.v v4, (a2)
    addi a2, a2, (4*\bytes)
    .endr
    finish \name
    .endm

    nibble nib4, (VEC_VLEN/8), m1, m4
    nibble nib2, (VEC_VLEN/16), mf2, m2
    nibble nib1, (VEC_VLEN/32), mf4, m1

// Eight m4 or m8 output columns would fill or exceed the whole file.
// Clear four or two columns at a time and read A again for each group.
// a3 keeps the start of the current row block across column groups.
    .macro columns startcol, rows, ncols, sew, group, extend, mac
    mv a0, a3
    addi a1, a4, \startcol
    vsetvli t0, zero, e32, m8, ta, ma
    vmv.v.i v16, 0
    vmv.v.i v24, 0
    vsetvli t0, zero, \sew, \group, ta, ma
1:
    vle8.v v0, (a0)
    addi a0, a0, \rows
    vle8.v v2, (a0)
    addi a0, a0, \rows
    .irp src, 0,2
    lb t0, 0(a1)
    lb t1, 1(a1)
    \extend v8, v\src
    .if \ncols == 4
    lb t2, 2(a1)
    lb t3, 3(a1)
    \mac v16, t0, v8
    \mac v20, t1, v8
    \mac v24, t2, v8
    \mac v28, t3, v8
    .else
    \mac v16, t0, v8
    \mac v24, t1, v8
    .endif
    addi a1, a1, 8
    .endr
    bltu a1, a5, 1b
    vsetvli t0, zero, e32, m8, ta, ma
    vse32.v v16, (a2)
    addi a2, a2, VEC_VLEN
    vse32.v v24, (a2)
    addi a2, a2, VEC_VLEN
    .endm

    .macro blocked name, ncols, sew, group, extend, mac
    start \name
    mv a3, a0
    .if \ncols == 4
    .irp col, 0,4
    columns \col, (VEC_VLEN/8), 4, \sew, \group, \extend, \mac
    .endr
    .else
    .irp col, 0,2,4,6
    columns \col, (VEC_VLEN/4), 2, \sew, \group, \extend, \mac
    .endr
    .endif
    finish \name
    .endm

    blocked word4, 4, e32, m4, vsext.vf4, vmacc.vx
    blocked widen4, 4, e16, m2, vsext.vf2, vwmacc.vx
#if VEC_VLEN == 128
    blocked word8, 2, e32, m8, vsext.vf4, vmacc.vx
    blocked widen8, 2, e16, m4, vsext.vf2, vwmacc.vx

// For m8 results, four signed halfword accumulators fit next to the
// unpacked inputs. Store each column before starting the second half.
    start nib8
    mv a3, a0
    .irp base, 0,4
    mv a0, a3
    addi a1, a4, \base
    vsetvli t0, zero, e16, m8, ta, ma
    vmv.v.i v16, -1
    vmv.v.i v24, -1
    vsetvli t0, zero, e8, m2, ta, ma
1:
    vle8.v v0, (a0)
    addi a0, a0, (VEC_VLEN/4)
    vsll.vi v2, v0, 4
    vsra.vi v0, v0, 4
    vsra.vi v2, v2, 4
    .irp col, 0,1,2,3
    lb t0, \col(a1)
    slli t1, t0, 60
    srai t0, t0, 4
    srai t1, t1, 60
    product vwmacc.vx, %(16+4*\col), t0, 0
    product vwmacc.vx, %(16+4*\col), t1, 2
    .endr
    addi a1, a1, 8
    bltu a1, a5, 1b
    vsetvli t0, zero, e32, m8, ta, ma
    .irp acc, 16,20,24,28
    vsext.vf2 v8, v\acc
    vadd.vi v8, v8, 1
    vse32.v v8, (a2)
    addi a2, a2, VEC_VLEN
    .endr
    .endr
    finish nib8
#endif
