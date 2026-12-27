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

// a0 = A, a1 = B, a2 = output, a3 = bytes per row, a4/a5 = A/B ends.
// Products are column major within a row block. All lengths are exact
// multiples of the unroll. .insn uses x numbers for vector and FP registers.
    .text
    .macro entry name
    .balign 64
    .global \name
    .type \name, @function
\name:
    .endm

    .macro done name
    ret
    .size \name, .-\name
    .endm

    .macro setup fmt, lmul=3
    .if \fmt
    li t3, 0x0600000000000010 + \lmul
    .else
    li t3, 0x10 + \lmul
    .endif
    vsetvl t1, zero, t3
    .endm

// An eight-register group occupies VLEN bytes.
#define GROUP VEC_VLEN

// Two unit-stride stores keep the m4 configuration for the next tile.
    .macro tile_store first, second
    vse32.v v\first, (a2)
    addi a2, a2, GROUP/2
    vse32.v v\second, (a2)
    addi a2, a2, GROUP/2
    .endm

// Start the first A and B loads before clearing C. On a row change,
// issue the next inputs before storing the two completed results.
    .macro load_pair
    vle32.v v0, (a0)
    vle32.v v8, (t0)
    addi a0, a0, GROUP/2
    addi t0, t0, GROUP/2
    .endm

    .macro clear_tiles pair=1
    vmv.v.i v16, 0
    vmv.v.i v20, 0
    .if \pair
    vmv.v.i v24, 0
    vmv.v.i v28, 0
    .endif
    .endm

#if VEC_VLEN == 256
// Two accumulators share each B group. The last update reads v4 and
// v12, leaving v0 and v8 available for the following row block.
// Int8 finishes sooner. Store v16 during its last update of v24 and
// put the v4 refill after the v24 store at a row change.
    .macro matrix name, op, fmt=0, short=0
    entry \name
    setup \fmt, 2
    mv t0, a1
    load_pair
    clear_tiles
1:
    .insn r 0x57, \fmt, \op, x16, x0, x8
2:
    vle32.v v4, (a0)
    addi a0, a0, GROUP/2
3:
    .insn r 0x57, \fmt, \op, x24, x4, x8
    vle32.v v0, (a0)
    vle32.v v12, (t0)
    addi a0, a0, GROUP/2
    addi t0, t0, GROUP/2
    .insn r 0x57, \fmt, \op, x16, x0, x12
    vle32.v v4, (a0)
    addi a0, a0, GROUP/2
    .if \short
    bltu a0, a4, 4f
    tile_store 16, 20
4:
    .endif
    .insn r 0x57, \fmt, \op, x24, x4, x12
    beq t0, a5, 5f
    load_pair
    j 1b
5:
    beq a0, a4, 6f
    // Start the new block in v16 while v24 still holds the old one.
    mv t0, a1
    load_pair
    tile_store 16, 20
    vmv.v.i v16, 0
    vmv.v.i v20, 0
    .insn r 0x57, \fmt, \op, x16, x0, x8
    .if !\short
    vle32.v v4, (a0)
    addi a0, a0, GROUP/2
    .endif
    tile_store 24, 28
    vmv.v.i v24, 0
    vmv.v.i v28, 0
    .if \short
    j 2b
    .else
    j 3b
    .endif
6:
    .if !\short
    tile_store 16, 20
    .endif
    tile_store 24, 28
    done \name
    .endm

    matrix mm8, 0x75, 0, 1
    matrix mm4, 0x77
    matrix mmbf, 0x2b, 1

// A single tile alternates two pairs of m4 inputs across K.
    .macro single name, op, fmt=0
    entry \name
    setup \fmt, 2
    mv t0, a1
    load_pair
    clear_tiles 0
1:
    vle32.v v12, (t0)
    .insn r 0x57, \fmt, \op, x16, x0, x8
    vle32.v v4, (a0)
    addi a0, a0, GROUP/2
    addi t0, t0, GROUP/2
    .insn r 0x57, \fmt, \op, x16, x4, x12
    beq t0, a5, 2f
    load_pair
    j 1b
2:
    tile_store 16, 20
    done \name
    .endm

    single one8, 0x75
    single one4, 0x77
    single onebf, 0x2b, 1
#else
// Two row tiles by two column tiles. B starts over every eight rows.
    .macro dual name, op
    entry \name
    setup 0, 2
    slli t2, a3, 2
    mv t0, a1
    add t1, a1, t2
    load_pair
    clear_tiles
1:
    .insn r 0x57, 0, \op, x16, x0, x8
    vle32.v v4, (a0)
    addi a0, a0, GROUP/2
6:
    .insn r 0x57, 0, \op, x24, x4, x8
    vle32.v v12, (t1)
    addi t1, t1, GROUP/2
    .insn r 0x57, 0, \op, x20, x0, x12
    // Store four rows early only on the last block.
    bltu a0, a4, 2f
    tile_store 16, 20
2:
    .insn r 0x57, 0, \op, x28, x4, x12
    beq t1, a5, 3f
    load_pair
    j 1b
3:
    beq a0, a4, 4f
    mv t0, a1
    add t1, a1, t2
    // Start the next four rows between stores of the current eight.
    load_pair
    tile_store 16, 20
    vmv.v.i v16, 0
    vmv.v.i v20, 0
    .insn r 0x57, 0, \op, x16, x0, x8
    vle32.v v4, (a0)
    addi a0, a0, GROUP/2
    tile_store 24, 28
    vmv.v.i v24, 0
    vmv.v.i v28, 0
    j 6b
4:
    tile_store 24, 28
    done \name
    .endm

    dual mm4, 0x77
    dual mm8, 0x75

// A full m8 step amortizes the longer BF16 pipeline. Reuse the A
// group across two four-column products before advancing K.
    entry mmbf
    setup 1
    slli t2, a3, 2
    mv t0, a1
    add t1, a1, t2
    vle32.v v0, (a0)
    vle32.v v8, (t0)
    vmv.v.i v16, 0
1:
    .insn r 0x57, 1, 0x2b, x16, x0, x8
    vle32.v v24, (t1)
    addi a0, a0, GROUP
    addi t0, t0, GROUP
    addi t1, t1, GROUP
    .insn r 0x57, 1, 0x2b, x20, x0, x24
    beq t1, a5, 2f
    vle32.v v0, (a0)
    vle32.v v8, (t0)
    j 1b
2:
    beq a0, a4, 3f
    mv t0, a1
    add t1, a1, t2
    vle32.v v0, (a0)
    vle32.v v8, (t0)
    vse32.v v16, (a2)
    addi a2, a2, GROUP
    vmv.v.i v16, 0
    j 1b
3:
    vse32.v v16, (a2)
    done mmbf
#endif

    .macro clear groups
    vsetvli t0, zero, e32, m8, ta, ma
    vmv.v.i v16, 0
    .if \groups == 2
    vmv.v.i v24, 0
    .endif
    .endm

    .macro store groups, configured=0
    .if !\configured
    vsetvli t0, zero, e32, m8, ta, ma
    .endif
    vse32.v v16, (a2)
    addi a2, a2, GROUP
    .if \groups == 2
    vse32.v v24, (a2)
    addi a2, a2, GROUP
    .endif
    .endm

// Two m8 loads supply eight K steps at m2, or sixteen at m1. Each
// scalar load fetches two columns. The first dot uses the low word.
// Shift the next high word into place while consuming the current B.
    .altmacro
    .macro dot d, scalar, v
    .insn r 0x57, 6, 0x59, x\d, \scalar, x\v
    .endm

// Update eight columns. The optional refill starts after column 3.
    .macro column v, groups, last=0, refill=-1
    dot 16, t0, \v
    dot %(16+\groups), t1, \v
    .if !\last
    ld t0, 0(a1)
    .endif
    dot %(16+2*\groups), t2, \v
    .if !\last
    ld t2, 8(a1)
    .endif
    dot %(16+3*\groups), t3, \v
    .if \refill >= 0
    fill \refill, \groups
    .endif
    .if !\last
    srli t1, t0, 32
    .elseif \groups == 2
    // Store columns 0..3 while finishing 4..7.
    store 1
    vsetvli a3, zero, e32, m2, ta, ma
    .endif
    dot %(16+4*\groups), t4, \v
    .if !\last
    ld t4, 16(a1)
    .endif
    dot %(16+5*\groups), t5, \v
    .if !\last
    srli t3, t2, 32
    .endif
    dot %(16+6*\groups), t6, \v
    .if !\last
    ld t6, 24(a1)
    .endif
    dot %(16+7*\groups), a6, \v
    .if !\last
    srli t5, t4, 32
    srli a6, t6, 32
    addi a1, a1, 32
    .endif
    .endm

    .macro fill bank, groups
    vsetvli a3, zero, e32, m8, ta, ma
    vle32.v v\bank, (a0)
    addi a0, a0, GROUP
    vsetvli a3, zero, e32, m\groups, ta, ma
    .endm

// At m2, begin the refill halfway through the first eight dots.
// At m1, let two K steps issue first. The bank lasts twice as long.
    .macro dot_bank start, groups
    .if \groups == 2
    column \start, 2, 0, %(8-\start)
    .else
    column \start, 1
    column %(\start+1), 1
    fill %(8-\start), 1
    .endif
    .irp i, 2,3,4,5,6,7
    .if (\i % \groups) == 0
    column %(\start+\i), \groups
    .endif
    .endr
    .endm

    .macro packed name, groups
    entry \name
    // The scalar pointer leads by one step. a7 marks the last bank.
    addi a7, a5, -(8/\groups-1)*32
    mv a5, a1
    vsetvli a3, zero, e32, m8, ta, ma
    vle32.v v0, (a0)
    addi a0, a0, GROUP
1:
    vmv.v.i v16, 0
    .if \groups == 2
    vmv.v.i v24, 0
    .endif
    ld t0, 0(a1)
    ld t2, 8(a1)
    ld t4, 16(a1)
    ld t6, 24(a1)
    srli t1, t0, 32
    srli t3, t2, 32
    srli t5, t4, 32
    srli a6, t6, 32
    addi a1, a1, 32
    vsetvli a3, zero, e32, m\groups, ta, ma
2:
    dot_bank 0, \groups
    beq a1, a7, 4f
    dot_bank 8, \groups
    j 2b
4:
    // Consume the last bank while fetching the first of the next block.
    column 8, \groups
    .if \groups == 2
    beq a0, a4, 5f
    fill 0, \groups
5:
    .endif
    .irp v, 9,10,11,12,13,14,15
    .if (\v % \groups) == 0
    column \v, \groups, (\v == (16 - \groups))
    .endif
    .endr
    vsetvli a3, zero, e32, m8, ta, ma
    .if \groups == 2
    vse32.v v24, (a2)
    addi a2, a2, GROUP
    mv a1, a5
    bltu a0, a4, 1b
    .else
    vse32.v v16, (a2)
    .endif
    done \name
    .endm

    packed vx2, 2
#if VEC_VLEN == 256
    packed vx1, 1
#endif

// Each signed nibble becomes the high half of a signed byte in both
// operands. Undo the common factor of 256 once, before the output store.
// Even 512 products of (-128)*(-128) fit a signed 32-bit accumulator.
    .macro four lo, hi, d0, d1, d2, d3
    lw t0, 0(a7)
    lw t1, 4(a7)
    lw t2, 8(a7)
    lw t3, 12(a7)
    addi a7, a7, 16
    slli t4, t0, 4
    slli t5, t1, 4
    slli t6, t2, 4
    slli a6, t3, 4
    and t0, t0, a3
    and t1, t1, a3
    and t2, t2, a3
    and t3, t3, a3
    .insn r 0x57, 6, 0x59, x\d0, t0, x\hi
    .insn r 0x57, 6, 0x59, x\d1, t1, x\hi
    and t4, t4, a3
    and t5, t5, a3
    .insn r 0x57, 6, 0x59, x\d2, t2, x\hi
    .insn r 0x57, 6, 0x59, x\d3, t3, x\hi
    and t6, t6, a3
    and a6, a6, a3
    .insn r 0x57, 6, 0x59, x\d0, t4, x\lo
    .insn r 0x57, 6, 0x59, x\d1, t5, x\lo
    .insn r 0x57, 6, 0x59, x\d2, t6, x\lo
    .insn r 0x57, 6, 0x59, x\d3, a6, x\lo
    .endm

    .macro q4 name, groups
    entry \name
    li a3, 0xf0f0f0f0
    vsetvli t0, zero, e8, m4, ta, ma
    vle8.v v0, (a0)
    addi a0, a0, GROUP/2
1:
    mv a7, a1
    clear \groups
2:
    .irp bank, 0,4
    vsetvli t0, zero, e8, m4, ta, ma
    .if \bank == 0
    vand.vi v8, v0, -16
    vle8.v v4, (a0)
    .else
    vand.vi v12, v4, -16
    // At a row boundary fetch the next block during the last dots.
    beq a0, a4, 3f
    vle8.v v0, (a0)
    .endif
    addi a0, a0, GROUP/2
3:
    vsll.vi v\bank, v\bank, 4
    vsetvli t0, zero, e32, m\groups, ta, ma
    .irp v, 0,1,2,3
    .if \groups == 1
    four %(\bank+\v), %(8+\bank+\v), 16,17,18,19
    four %(\bank+\v), %(8+\bank+\v), 20,21,22,23
    .elseif (\v % 2) == 0
    four %(\bank+\v), %(8+\bank+\v), 16,18,20,22
    four %(\bank+\v), %(8+\bank+\v), 24,26,28,30
    .endif
    .endr
    .endr
    bltu a7, a5, 2b
    vsetvli t0, zero, e32, m8, ta, ma
    vsra.vi v16, v16, 8
    store 1, 1
    .if \groups == 2
    vsra.vi v24, v24, 8
    vse32.v v24, (a2)
    addi a2, a2, GROUP
    bltu a0, a4, 1b
    .endif
    done \name
    .endm

    q4 q4x2, 2
#if VEC_VLEN == 256
    q4 q4x1, 1
#endif
    .noaltmacro

// Four scalar columns at a time, m2 inputs and m4 accumulators.
// Prefetch the next A group while updating the current four columns.
// After the first panel, replay the same rows for the other columns.
    entry vf2
    slli t2, a3, 2
    add a7, a1, t2
    li t1, GROUP/8
    mul t1, t1, a3
    vsetvli t0, zero, e16, m2, ta, ma
    vle16.v v0, (a0)
    addi a0, a0, GROUP/4
1:
    clear 2
    vsetvli t0, zero, e16, m2, ta, ma
2:
    .irp v, 0,2,4,6
    flh ft0, 0(a1)
    flh ft1, 2(a1)
    flh ft2, 4(a1)
    flh ft3, 6(a1)
    addi a1, a1, 8
    .insn r 0x57, 5, 0x77, x16, x0, x\v
    .if \v == 6
    bne a1, a7, 3f
    beq a1, a5, 4f
    sub a0, a0, t1
    j 3f
4:
    beq a0, a4, 5f
3:
    vle16.v v0, (a0)
    .elseif \v == 4
    vle16.v v6, (a0)
    .elseif \v == 2
    vle16.v v4, (a0)
    .else
    vle16.v v2, (a0)
    .endif
    addi a0, a0, GROUP/4
5:
    .insn r 0x57, 5, 0x77, x20, x1, x\v
    .insn r 0x57, 5, 0x77, x24, x2, x\v
    .insn r 0x57, 5, 0x77, x28, x3, x\v
    .endr
    bltu a1, a7, 2b
    store 2
    beq a1, a5, 6f
    mv a7, a5
    j 1b
6:
#if VEC_VLEN == 128
    // Restart B for the second set of sixteen rows.
    bgeu a0, a4, 7f
    sub a7, a5, t2
    sub a1, a7, t2
    j 1b
7:
#endif
    done vf2

#if VEC_VLEN == 256
// Eight rows fit in mf2, leaving room for all eight columns at m1.
    entry vfh
    vsetvli t0, zero, e16, mf2, ta, ma
    vle16.v v0, (a0)
    addi a0, a0, 16
    clear 1
    vsetvli t0, zero, e16, mf2, ta, ma
1:
    .irp v, 0,1,2,3
    flh ft0, 0(a1)
    flh ft1, 2(a1)
    flh ft2, 4(a1)
    flh ft3, 6(a1)
    flh ft4, 8(a1)
    flh ft5, 10(a1)
    flh ft6, 12(a1)
    flh ft7, 14(a1)
    addi a1, a1, 16
    .insn r 0x57, 5, 0x77, x16, x0, x\v
    .insn r 0x57, 5, 0x77, x17, x1, x\v
    .if \v == 3
    beq a1, a5, 2f
    vle16.v v0, (a0)
    .elseif \v == 2
    vle16.v v3, (a0)
    .elseif \v == 1
    vle16.v v2, (a0)
    .else
    vle16.v v1, (a0)
    .endif
    addi a0, a0, 16
2:
    .insn r 0x57, 5, 0x77, x18, x2, x\v
    .insn r 0x57, 5, 0x77, x19, x3, x\v
    .insn r 0x57, 5, 0x77, x20, x4, x\v
    .insn r 0x57, 5, 0x77, x21, x5, x\v
    .insn r 0x57, 5, 0x77, x22, x6, x\v
    .insn r 0x57, 5, 0x77, x23, x7, x\v
    .endr
    bltu a1, a5, 1b
    store 1
    done vfh

// Replication trades a larger panel for a vector second operand.
    entry bvv
    vsetvli t0, zero, e16, m4, ta, ma
    vle16.v v0, (a0)
    vle16.v v4, (a1)
    addi a0, a0, 128
    addi a1, a1, 128
    vmv.v.i v16, 0
    vmv.v.i v20, 0
1:
    vle16.v v8, (a0)
    vle16.v v12, (a1)
    .insn r 0x57, 1, 0x77, x16, x0, x4
    addi a0, a0, 128
    addi a1, a1, 128
    beq a1, a5, 2f
    vle16.v v0, (a0)
    vle16.v v4, (a1)
    .insn r 0x57, 1, 0x77, x16, x8, x12
    addi a0, a0, 128
    addi a1, a1, 128
    j 1b
2:
    .insn r 0x57, 1, 0x77, x16, x8, x12
    vse16.v v16, (a2)
    addi a2, a2, 128
    vse16.v v20, (a2)
    done bvv
#endif
