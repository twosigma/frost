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

// Matrix-vector kernels for packed 4-bit weights. See q4_kernels.h for
// layouts and prototypes. All compute the same FP32 words and FP flags.
//
//   dot4_32     loads 256 bytes at a time and finishes the eight dots
//               of a block before it converts and adds that block's sums.
//   dot4_split  loads 128 bytes at a time and keeps the sums of two
//               blocks, in v0 and v4. It converts and adds one block between
//               the dots of the next one. The forms it uses are those that
//               FROST_DOT_FP_PAIR=1 runs side by side.
//   dot4_stream puts all scales after the last tile and starts reading
//               the next tile before finishing the current one.
//
// Packed dots use Zvdot4a8i draft 0.7 (formerly `Zvqdotq`). The .insn form lets
// an assembler that does not know the extension build them; xN names vector
// register N.

// In a dual-width image the caller selects these routines at VLEN 256
// and the wide routines in vec_dot_macs/panels.S at VLEN 512.
#ifndef VEC_VLEN
#define VEC_VLEN 256
#endif

// A panel holds 32 rows of four bytes. Its second copy starts two
// registers later at VLEN 512 and four registers later at VLEN 256.
#if VEC_VLEN == 512
#define TWO_PANELS m4
#define PANEL m2
#define SCALES m1
#define SECOND8 10
#define SECOND16 18
#define SECOND24 26
#else
#define TWO_PANELS m8
#define PANEL m4
#define SCALES m2
#define SECOND8 12
#define SECOND16 20
#define SECOND24 28
#endif

    .text

// vdot4a.vx vd, vs2, rs1: signed weights
    .macro dot d, w, q
    .insn r 0x57, 6, 0x59, x\d, \q, x\w
    .endm

// vdot4aus.vx vd, vs2, rs1: unsigned weights
    .macro us d, w, q
    .insn r 0x57, 6, 0x5d, x\d, \q, x\w
    .endm

// Read activations 4k to 4k+3 of the block at a5. A block is 34 bytes long, so
// the word can start at an odd halfword: read two halfwords. Clobbers s0.
    .macro coef reg, k
    lhu     \reg, 2+4*\k(a5)
    lhu     s0, 4+4*\k(a5)
    slli    s0, s0, 16
    or      \reg, \reg, s0
    .endm

// out = -8 * (sum of the 16 signed bytes in x0 to x3). Each row stores the
// first 16 weights of a block with 8 added, and starting the integer sums at
// this value removes the excess. Add 128 to each byte, sum adjacent pairs in
// 16-bit lanes, sum the lanes with a multiply and subtract 16 * 128. No lane
// carries into the next one. Expects s1 to s3 from bias_masks. Clobbers t4,
// tmp, s0 and s4.
    .macro bias out, tmp, x0, x1, x2, x3
    slli    t4, \x1, 32
    or      t4, t4, \x0
    xor     t4, t4, s1
    slli    \tmp, \x3, 32
    or      \tmp, \tmp, \x2
    xor     \tmp, \tmp, s1
    srli    s0, t4, 8
    srli    s4, \tmp, 8
    and     t4, t4, s2
    and     \tmp, \tmp, s2
    and     s0, s0, s2
    and     s4, s4, s2
    add     t4, t4, \tmp
    add     s0, s0, s4
    add     t4, t4, s0
    mul     \out, t4, s3
    srli    \out, \out, 48
    addi    \out, \out, -2048
    neg     \out, \out
    slli    \out, \out, 3
    .endm

    .macro bias_masks
    li      s1, 0x8080808080808080
    li      s2, 0x00ff00ff00ff00ff
    li      s3, 0x0001000100010001
    .endm

// Load the next 256 bytes of weights. Leaves two panels configured at e32.
    .macro fetch reg
    vsetvli s0, zero, e32, TWO_PANELS, ta, ma
    vle32.v \reg, (a3)
    addi    a3, a3, 256
    .endm

// void dot4_32(int n, float *s, size_t bs, const void *vx, const void *vy,
//              int nr, int nc)
//
// a0 blocks per tile, a1 output, a2 weight bytes per tile, a3 weights,
// a4 activations, a5 current block, a6 rows left, a7 blocks left, t6 scales.
// v0 integer sums, v4 FP32 results, v8 and v16 weights, v24 low nibbles, then
// scales and their products.
    .p2align 4
    .globl  dot4_32
    .type   dot4_32, @function
dot4_32:
    addi    sp, sp, -48
    sd      s0, 0(sp)
    sd      s1, 8(sp)
    sd      s2, 16(sp)
    sd      s3, 24(sp)
    sd      s4, 32(sp)
    srli    a0, a0, 5
    slli    a2, a0, 9
    bias_masks
.Ltile:
    mv      a5, a4
    mv      a7, a0
    add     t6, a3, a2
    fetch   v8
    fetch   v16
    vsetvli s0, zero, e32, PANEL, ta, ma
    vmv.v.i v4, 0
.Lblock:
    flh     fa0, 0(a5)
    coef    t0, 0
    coef    t1, 1
    coef    t2, 2
    coef    t3, 3
    bias    t4, t5, t0, t1, t2, t3
    vmv.v.x v0, t4
    coef    t4, 4
    coef    t5, 5
    vsetvli s0, zero, e8, TWO_PANELS, ta, ma
    vand.vi v24, v8, 15
    vsra.vi v8, v8, 4
    vsetvli s0, zero, e32, PANEL, ta, ma
    dot     0, 8, t4
    dot     0, SECOND8, t5
    us      0, 24, t0
    addi    a7, a7, -1
    beqz    a7, 1f
    fetch   v8
    vsetvli s0, zero, e32, PANEL, ta, ma
1:  us      0, SECOND24, t1
    coef    t4, 6
    coef    t5, 7
    vsetvli s0, zero, e8, TWO_PANELS, ta, ma
    vand.vi v24, v16, 15
    vsra.vi v16, v16, 4
    vsetvli s0, zero, e32, PANEL, ta, ma
    us      0, 24, t2
    us      0, SECOND24, t3
    vsetvli zero, zero, e16, SCALES, ta, ma
    vle16.v v24, (t6)
    vsetvli zero, zero, e32, PANEL, ta, ma
    dot     0, 16, t4
    dot     0, SECOND16, t5
    addi    t6, t6, 64
    addi    a5, a5, 34
    // Each FP32 result adds its blocks in order. The FP instructions work on
    // disjoint registers, so they can overlap.
    vsetvli s0, zero, e16, m1, ta, ma
    vfwmul.vf v28, v24, fa0
    beqz    a7, 2f
    fetch   v16
#if VEC_VLEN == 512
2:  vsetvli s0, zero, e32, m1, ta, ma
    vfcvt.f.x.v v0, v0
    vfcvt.f.x.v v1, v1
#else
    vsetvli s0, zero, e16, m1, ta, ma
2:  vfwmul.vf v30, v25, fa0
    vsetvli zero, zero, e32, m2, ta, ma
    vfcvt.f.x.v v0, v0
    vfcvt.f.x.v v2, v2
    vsetvli s0, zero, e32, m1, ta, ma
#endif
    vfmacc.vv v4, v0, v28
    vfmacc.vv v5, v1, v29
#if VEC_VLEN == 256
    vfmacc.vv v6, v2, v30
    vfmacc.vv v7, v3, v31
#endif
    vsetvli s0, zero, e32, PANEL, ta, ma
    bnez    a7, .Lblock
    vse32.v v4, (a1)
    mv      a3, t6
    addi    a6, a6, -32
    addi    a1, a1, 128
    bnez    a6, .Ltile
    ld      s0, 0(sp)
    ld      s1, 8(sp)
    ld      s2, 16(sp)
    ld      s3, 24(sp)
    ld      s4, 32(sp)
    addi    sp, sp, 48
    ret
    .size   dot4_32, . - dot4_32

// Load the next 128-byte panel. Expects one e32 panel.
    .macro panel_load w
    vle32.v v\w, (a3)
    addi    a3, a3, 128
    .endm

// Split the panel in \w: low nibbles to v16, signed high nibbles in place.
// Add the high-nibble dot with \x to the sums in \cur.
    .macro high cur, w, x
    vsetvli s0, zero, e8, PANEL, ta, ma
    vand.vi v16, v\w, 15
    vsra.vi v\w, v\w, 4
    vsetvli s0, zero, e32, PANEL, ta, ma
    dot     \cur, \w, \x
    .endm

// Panel 2 of a block, with the block's scale products in v12.
    .macro third cur, scale, x2
    high    \cur, 20, t4
    vsetvli zero, zero, e16, SCALES, ta, ma
    vfwmul.vf v12, v28, \scale
    vsetvli zero, zero, e32, PANEL, ta, ma
    us      \cur, 16, \x2
    .endm

// One block of dot4_split. On entry v20 and v24 hold panels 0 and 1, \x0 to
// \x3 the first 16 activations, t4 and t5 the next eight, and s9 the bias. The
// integer sums go to v\cur. Unless \first is 1, the block also converts the
// previous sums in v\prev and adds them to the results in v8. It reads the next
// block into \nextscale, \y0 to \y3, t4, t5, s9, v20 and v24. The last block of
// a tile branches to its matching tail after panel 1.
    .macro step cur, prev, scale, nextscale, x0, x1, x2, x3, y0, y1, y2, y3, first, name
    vmv.v.x v\cur, s9
    high    \cur, 20, t4
    .if !\first
    vfcvt.f.x.v v\prev, v\prev
    .endif
    vsetvli zero, zero, e16, SCALES, ta, ma
    vle16.v v28, (t6)
    vsetvli zero, zero, e32, PANEL, ta, ma
    us      \cur, 16, \x0
    panel_load 20
    coef    t4, 6
    high    \cur, 24, t5
    .if !\first
    vfmacc.vv v8, v\prev, v12
    .endif
    us      \cur, 16, \x1
    panel_load 24
    coef    t5, 7
    addi    t6, t6, 64
    addi    a5, a5, 34
    addi    a7, a7, -1
    beqz    a7, .Ltail\cur\()_\name
    flh     \nextscale, 0(a5)
    coef    \y0, 0
    coef    \y1, 1
    coef    \y2, 2
    coef    \y3, 3
    third   \cur, \scale, \x2
    panel_load 20
    bias    s9, s9, \y0, \y1, \y2, \y3
    coef    t4, 4
    high    \cur, 24, t5
    us      \cur, 16, \x3
    panel_load 24
    coef    t5, 5
    .endm

// Panels 2 and 3 of a tile's last block, then its conversion and addition.
// In the stream layout t6 already points at the next scales and a3
// at the next payload. Refill each bank only after its last use.
    .macro last cur, scale, x2, x3, name, stream
.Ltail\cur\()_\name:
    third   \cur, \scale, \x2
    .if \stream
    addi    a6, a6, -32
    beqz    a6, 1f
    panel_load 20
1:
    .endif
    high    \cur, 24, t5
    us      \cur, 16, \x3
    .if \stream
    beqz    a6, 2f
    panel_load 24
2:
    .endif
    vfcvt.f.x.v v\cur, v\cur
    vfmacc.vv v8, v\cur, v12
    .endm

// Integer registers as in dot4_32. Even blocks use v0, fa0 and t0 to t3. Odd
// blocks use v4, fa1 and s5 to s8. v8 FP32 results, v12 scale products, v16 low
// nibbles, v20 and v24 panels, v28 scales.
    .macro split name, stream
    .p2align 4
    .globl  \name
    .type   \name, @function
\name:
    addi    sp, sp, -80
    sd      s0, 0(sp)
    sd      s1, 8(sp)
    sd      s2, 16(sp)
    sd      s3, 24(sp)
    sd      s4, 32(sp)
    sd      s5, 40(sp)
    sd      s6, 48(sp)
    sd      s7, 56(sp)
    sd      s8, 64(sp)
    sd      s9, 72(sp)
    srli    a0, a0, 5
    slli    a2, a0, 9
    bias_masks
    .if \stream
    srli    s0, a6, 5
    mul     t6, a2, s0
    add     t6, t6, a3
    vsetvli s0, zero, e32, PANEL, ta, ma
    panel_load 20
    panel_load 24
    .endif
.Lsplit_tile\@:
    mv      a5, a4
    mv      a7, a0
    .if !\stream
    add     t6, a3, a2
    .endif
    vsetvli s0, zero, e32, PANEL, ta, ma
    vmv.v.i v8, 0
    .if !\stream
    panel_load 20
    panel_load 24
    .endif
    flh     fa0, 0(a5)
    coef    t0, 0
    coef    t1, 1
    coef    t2, 2
    coef    t3, 3
    bias    s9, s9, t0, t1, t2, t3
    coef    t4, 4
    coef    t5, 5
    step    0, 4, fa0, fa1, t0, t1, t2, t3, s5, s6, s7, s8, 1, \name
.Lsplit_pair\@:
    step    4, 0, fa1, fa0, s5, s6, s7, s8, t0, t1, t2, t3, 0, \name
    step    0, 4, fa0, fa1, t0, t1, t2, t3, s5, s6, s7, s8, 0, \name
    j       .Lsplit_pair\@
    last    4, fa1, s7, s8, \name, \stream
    j       .Lsplit_store\@
    last    0, fa0, t2, t3, \name, \stream
.Lsplit_store\@:
    vse32.v v8, (a1)
    .if !\stream
    mv      a3, t6
    addi    a6, a6, -32
    .endif
    addi    a1, a1, 128
    bnez    a6, .Lsplit_tile\@
    ld      s0, 0(sp)
    ld      s1, 8(sp)
    ld      s2, 16(sp)
    ld      s3, 24(sp)
    ld      s4, 32(sp)
    ld      s5, 40(sp)
    ld      s6, 48(sp)
    ld      s7, 56(sp)
    ld      s8, 64(sp)
    ld      s9, 72(sp)
    addi    sp, sp, 80
    ret
    .size   \name, . - \name
    .endm

    split   dot4_split, 0

    .section .text.dot4_stream, "ax", @progbits
    split   dot4_stream, 1
