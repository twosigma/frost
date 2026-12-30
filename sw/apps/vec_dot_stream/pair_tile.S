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

// Internal to dot4_pair. a0 = columns, a1 = output, a2 = stride in floats,
// a3 = tile, a4 = paired input. Requires 32 outputs and VLEN 256 or 512.
// Two rows, one tile. a4 holds 68 bytes per block. The final two
// FP16 words are scales. a5 and t2 walk the words and the scales.
    .text
    .macro fetch d, both
    vsetvli t4, zero, e32, \both, ta, ma
    vle32.v v\d, (a3)
    addi a3, a3, 256
    .endm
    .macro unpack both
    vsetvli t4, zero, e8, \both, ta, ma
    vand.vi v24, v16, 15
    vsra.vi v16, v16, 4
    vadd.vi v24, v24, -8
    .endm
    .macro words p
    lw t0, 4*\p(a5)
    lw t1, 4*\p+32(a5)
    .endm
    .macro dot d, w, x
    .insn r 0x57, 6, 0x59, x\d, \x, x\w
    .endm
    .macro issue w, p, acc
    words \p
    dot 8, \w, t0
    dot \acc, \w, t1
    .endm

// v0 and its neighbour hold FP sums. v8 and its neighbour hold 32-bit
// integer subtotals. The two banks at v16 and v24 alternate as inputs.
// After the last two words have been read from each group, v16 can
// take the weight scales and v24 can take both FP scale products.
    .macro tile both, panel, scales, fp, acc, hi, lo
    addi t2, a4, 64
    mv a5, a4
    slli t3, a0, 4
    add t3, t3, a3
    srli a7, a0, 5
    fetch 16, \both
    vmv.v.i v0, 0
.Lblock\@:
    vmv.v.i v8, 0
    flh ft0, 0(t2)
    flh ft1, 2(t2)
    addi t2, t2, 68
    unpack \both
    vsetvli t4, zero, e32, \panel, ta, ma
    issue 16, 4, \acc
    issue \hi, 5, \acc
    fetch 16, \both
    vsetvli t4, zero, e32, \panel, ta, ma
    issue 24, 0, \acc
    issue \lo, 1, \acc
    unpack \both
    vsetvli t4, zero, e32, \panel, ta, ma
    issue 16, 6, \acc
    vsetvli zero, zero, e16, \scales, ta, ma
    vle16.v v16, (t3)
    addi t3, t3, 64
    vsetvli zero, zero, e32, \panel, ta, ma
    issue \hi, 7, \acc
    issue 24, 2, \acc
    words 3
    addi a5, a5, 68
    addi a7, a7, -1
    dot 8, \lo, t0
    vsetvli zero, zero, e16, \scales, ta, ma
    vfwmul.vf v24, v16, ft0
    vsetvli zero, zero, e32, \panel, ta, ma
    dot \acc, \lo, t1
    vfcvt.f.x.v v8, v8
    vsetvli zero, zero, e16, \scales, ta, ma
    vfwmul.vf v\lo, v16, ft1
    beqz a7, .Lend\@
    fetch 16, \both
.Lend\@:
    vsetvli t4, zero, e32, \panel, ta, ma
    vfcvt.f.x.v v\acc, v\acc
    vfmacc.vv v0, v8, v24
    vfmacc.vv v\fp, v\acc, v\lo
    beqz a7, .Lstore\@
    vsetvli t4, zero, e32, \both, ta, ma
    j .Lblock\@
.Lstore\@:
    vse32.v v0, (a1)
    slli a2, a2, 2
    add a1, a1, a2
    vse32.v v\fp, (a1)
    ret
    .endm

    .p2align 5
    .globl dot4_pair_tile
    .type dot4_pair_tile, @function
dot4_pair_tile:
    csrr t0, vlenb
    li t1, 64
    beq t0, t1, .Lwide
    tile m8, m4, m2, 4, 12, 20, 28
.Lwide:
    tile m4, m2, m1, 2, 10, 18, 26
    .size dot4_pair_tile, .-dot4_pair_tile
