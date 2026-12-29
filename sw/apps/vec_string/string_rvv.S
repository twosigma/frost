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

// Memory routines: memset_rvv and backward overlapping memmove_rvv use e8/m8
// vector loops. memcpy_rvv (and forward memmove_rvv) copies 64-bit doublewords
// for naturally aligned 8..64-byte inputs (with any 1..7-byte remainder via
// e8/m8). Copies of 256 bytes and up reserve 128 bytes for a word tail and
// round the vector prefix down to a multiple of 64 bytes. A 128-byte prefix
// uses a single e8/m8 strip before choosing a word or byte-vector tail.
// Larger aligned prefixes use an e8/m8 loop. The aligned tail uses scalar
// words and can finish a subword remainder without another vector pass.
// Other cases use the e8/m8 vector loop.
// String entries check their first byte before vector
// setup, probe short inputs in scalar code (with a 256-byte aligned doubleword
// prefix in memcmp_rvv_bulk), and use bounded fault-only-first chunks for
// unknown lengths.

    .text

#ifdef VSTR_STABLE_LAYOUT
// Original benchmark code slots retain the addresses of the other kernels.
    .globl  memcpy_rvv_layout
    .type   memcpy_rvv_layout, @function
memcpy_rvv_layout:
    mv      a3, a0
1:  vsetvli t0, a2, e8, m8, ta, ma
    vle8.v  v0, (a1)
    add     a1, a1, t0
    sub     a2, a2, t0
    vse8.v  v0, (a3)
    add     a3, a3, t0
    bnez    a2, 1b
    ret
    .size   memcpy_rvv_layout, . - memcpy_rvv_layout

    .globl  memmove_rvv_layout
    .type   memmove_rvv_layout, @function
memmove_rvv_layout:
    sub     t1, a0, a1
    bgeu    t1, a2, memcpy_rvv_layout
    add     t2, a0, a2
    add     t3, a1, a2
1:  vsetvli t0, a2, e8, m8, ta, ma
    sub     t2, t2, t0
    sub     t3, t3, t0
    vle8.v  v0, (t3)
    vse8.v  v0, (t2)
    sub     a2, a2, t0
    bnez    a2, 1b
    ret
    .size   memmove_rvv_layout, . - memmove_rvv_layout
#endif

// void *memset_rvv(void *dst, int c, size_t n)
    .globl  memset_rvv
    .type   memset_rvv, @function
memset_rvv:
    mv      a3, a0
1:  vsetvli t0, a2, e8, m8, ta, ma
    vmv.v.x v0, a1
    vse8.v  v0, (a3)
    add     a3, a3, t0
    sub     a2, a2, t0
    bnez    a2, 1b
    ret
    .size   memset_rvv, . - memset_rvv

#ifdef VSTR_STABLE_LAYOUT
#include "string_layout.inc"
    .section .vstr_early.bulk,"ax",@progbits
#else
    .section .text.vstr_early,"ax",@progbits
#endif
    .balign 64

// int memcmp_rvv_bulk(const void *a, const void *b, size_t n)
// The header already checked n and compared the first byte.
    .globl  memcmp_rvv_bulk
    .type   memcmp_rvv_bulk, @function
memcmp_rvv_bulk:
    or      t2, a0, a1
    andi    t2, t2, 7
    bnez    t2, .Lcmp_unaligned
    li      t0, 256
    bltu    a2, t0, .Lcmp_scalar_words_start
    // An aligned scalar prefix handles medium sizes before vector admission.
    .irp pos, 0,8,16,24,32,40,48,56,64,72,80,88,96,104,112,120,128,136,144,152,160,168,176,184,192,200,208,216,224,232,240,248
    ld      t2, \pos(a0)
    ld      t3, \pos(a1)
    bne     t2, t3, .Lcmp_word_value_diff
    .endr
    addi    a0, a0, 256
    addi    a1, a1, 256
    addi    a2, a2, -256
    srli    a3, a2, 3
    beqz    a3, .Lcmp_tail
    j       .Lcmp_words
.Lcmp_small_words:
    srli    a3, a2, 3
    beqz    a3, .Lcmp_bytes
    // Handle the first aligned word without vector admission.
    ld      t2, 0(a0)
    ld      t3, 0(a1)
    bne     t2, t3, .Lcmp_word_value_diff
    addi    a0, a0, 8
    addi    a1, a1, 8
    addi    a2, a2, -8
    addi    a3, a3, -1
    beqz    a3, .Lcmp_tail
.Lcmp_words:
    vsetvli t0, a3, e64, m8, ta, ma
    vle64.v v0, (a0)
    vle64.v v8, (a1)
    vmsne.vv v16, v0, v8
    vfirst.m t1, v16
    bgez    t1, .Lcmp_word_diff
    slli    t0, t0, 3
    add     a0, a0, t0
    add     a1, a1, t0
    sub     a2, a2, t0
    srli    a3, a2, 3
    bnez    a3, .Lcmp_words
.Lcmp_tail:
    beqz    a2, .Lcmp_equal
.Lcmp_bytes:
    vsetvli t0, a2, e8, m8, ta, ma
    vle8.v  v0, (a0)
    vle8.v  v8, (a1)
    vmsne.vv v16, v0, v8
    vfirst.m t1, v16
    bgez    t1, .Lcmp_byte_diff
    add     a0, a0, t0
    add     a1, a1, t0
    sub     a2, a2, t0
    bnez    a2, .Lcmp_bytes
.Lcmp_equal:
    li      a0, 0
    ret
.Lcmp_byte_diff:
    add     a0, a0, t1
    add     a1, a1, t1
    lbu     t2, 0(a0)
    lbu     t3, 0(a1)
.Lcmp_difference:
    sub     a0, t2, t3
    ret
.Lcmp_word_diff:
    slli    t1, t1, 3
    add     a0, a0, t1
    add     a1, a1, t1
    ld      t2, 0(a0)
    ld      t3, 0(a1)
.Lcmp_word_value_diff:
    xor     t4, t2, t3
    ctz     t4, t4
    andi    t4, t4, -8
    srl     t2, t2, t4
    srl     t3, t3, t4
    andi    t2, t2, 255
    andi    t3, t3, 255
    sub     a0, t2, t3
    ret
    // Keep the long comparison path above at its existing offsets.
.Lcmp_unaligned:
    li      t0, 80
    bgtu    a2, t0, .Lcmp_bytes
    j       .Lcmp_scalar_bytes
.Lcmp_scalar_words_start:
    li      t0, 16
    bltu    a2, t0, .Lcmp_last_word
.Lcmp_scalar_pairs:
    ld      t2, 0(a0)
    ld      t3, 0(a1)
    bne     t2, t3, .Lcmp_word_value_diff
    ld      t2, 8(a0)
    ld      t3, 8(a1)
    bne     t2, t3, .Lcmp_word_value_diff
    addi    a2, a2, -16
    beqz    a2, .Lcmp_equal
    addi    a0, a0, 16
    addi    a1, a1, 16
    bgeu    a2, t0, .Lcmp_scalar_pairs
.Lcmp_last_word:
    li      t0, 8
    bltu    a2, t0, .Lcmp_scalar_bytes
    ld      t2, 0(a0)
    ld      t3, 0(a1)
    bne     t2, t3, .Lcmp_word_value_diff
    addi    a2, a2, -8
    beqz    a2, .Lcmp_equal
    addi    a0, a0, 8
    addi    a1, a1, 8
.Lcmp_scalar_bytes:
    beqz    a2, .Lcmp_equal
.Lcmp_scalar_byte:
    lbu     t2, 0(a0)
    lbu     t3, 0(a1)
    bne     t2, t3, .Lcmp_difference
    addi    a0, a0, 1
    addi    a1, a1, 1
    addi    a2, a2, -1
    bnez    a2, .Lcmp_scalar_byte
    j       .Lcmp_equal
    .size   memcmp_rvv_bulk, . - memcmp_rvv_bulk

// size_t strlen_rvv_bulk(const char *s), with s[0] known nonzero.
    .balign 64
    .globl  strlen_rvv_bulk
    .type   strlen_rvv_bulk, @function
strlen_rvv_bulk:
    mv      a3, a0
    andi    t0, a3, 7
    bnez    t0, .Llen_align_start
    li      t1, -1
    li      t2, 11
.Llen_words:
    ld      t0, 0(a3)
    orc.b   t0, t0
    bne     t0, t1, .Llen_word_found
    addi    a3, a3, 8
    addi    t2, t2, -1
    bnez    t2, .Llen_words
    sub     t0, a3, a0
    li      t1, 128
    sub     t0, t1, t0
.Llen_strip:
    vsetvli zero, t0, e8, m8, ta, ma
    vle8ff.v v8, (a3)
    vmseq.vi v0, v8, 0
    vfirst.m t2, v0
    bgez    t2, .Llen_found
    csrr    t1, vl
    add     a3, a3, t1
    li      t0, 128
    j       .Llen_strip
.Llen_word_found:
    not     t0, t0
    ctz     t0, t0
    srli    t0, t0, 3
    sub     a0, a3, a0
    add     a0, a0, t0
    ret
.Llen_align_start:
    addi    a3, a3, 1
.Llen_align:
    andi    t0, a3, 7
    beqz    t0, .Llen_aligned
    lbu     t0, 0(a3)
    beqz    t0, .Llen_scalar_found
    addi    a3, a3, 1
    j       .Llen_align
.Llen_aligned:
    li      t1, -1
    li      t2, 11
    j       .Llen_words
.Llen_scalar_found:
    sub     a0, a3, a0
    ret
.Llen_found:
    sub     a0, a3, a0
    add     a0, a0, t2
    ret
    .size   strlen_rvv_bulk, . - strlen_rvv_bulk

// char *strchr_rvv_bulk(const char *s, int c), with s[0] neither NUL nor c.
    .balign 64
    .globl  strchr_rvv_bulk
    .type   strchr_rvv_bulk, @function
strchr_rvv_bulk:
    mv      a3, a0
    slli    a2, a1, 8
    or      a2, a2, a1
    slli    t0, a2, 16
    or      a2, a2, t0
    slli    t0, a2, 32
    or      a2, a2, t0
    andi    t0, a0, 7
    beqz    t0, .Lchr_words
    addi    a0, a0, 1
.Lchr_align:
    andi    t0, a0, 7
    beqz    t0, .Lchr_words
    lbu     t0, 0(a0)
    beq     t0, a1, .Lchr_done
    beqz    t0, .Lchr_miss
    addi    a0, a0, 1
    j       .Lchr_align
.Lchr_words:
    .rept 11
    ld      t0, 0(a0)
    xor     t1, t0, a2
    orc.b   t1, t1
    orc.b   t0, t0
    and     t1, t1, t0
    not     t1, t1
    bnez    t1, .Lchr_word_found
    addi    a0, a0, 8
    .endr
    sub     t0, a0, a3
    li      t1, 128
    sub     t0, t1, t0
.Lchr_strip:
    vsetvli zero, t0, e8, m8, ta, ma
    vle8ff.v v8, (a0)
    vmseq.vx v16, v8, a1
    vmseq.vi v17, v8, 0
    vmor.mm v18, v16, v17
    vfirst.m t2, v18
    bgez    t2, .Lchr_found
    csrr    t1, vl
    add     a0, a0, t1
    li      t0, 128
    j       .Lchr_strip
.Lchr_word_found:
    ctz     t2, t1
    srli    t2, t2, 3
.Lchr_found:
    add     a0, a0, t2
    lbu     t3, 0(a0)
    beq     t3, a1, .Lchr_done
.Lchr_miss:
    li      a0, 0
.Lchr_done:
    ret
    .size   strchr_rvv_bulk, . - strchr_rvv_bulk

// char *strcpy_rvv_bulk(char *dst, const char *src), with src[0] copied and nonzero.
    .balign 64
    .globl  strcpy_rvv_bulk
    .type   strcpy_rvv_bulk, @function
strcpy_rvv_bulk:
    mv      a3, a0
#define RVV_COPY_OP(...) __VA_ARGS__ ;
#include "string_copy.inc"
#undef RVV_COPY_OP
    sb      a2, 0(a0)
    mv      a0, a3
    ret
    .size   strcpy_rvv_bulk, . - strcpy_rvv_bulk

// Callable entries retain the ordinary ABI for callers without the header.
    .globl  memcmp_rvv
    .type   memcmp_rvv, @function
memcmp_rvv:
    beqz    a2, .Lcmp_equal
    lbu     t2, 0(a0)
    lbu     t3, 0(a1)
    beq     t2, t3, memcmp_rvv_bulk
    sub     a0, t2, t3
    ret
    .size   memcmp_rvv, . - memcmp_rvv

    .globl  strlen_rvv
    .type   strlen_rvv, @function
strlen_rvv:
    lbu     t0, 0(a0)
    bnez    t0, strlen_rvv_bulk
    li      a0, 0
    ret
    .size   strlen_rvv, . - strlen_rvv

    .globl  strchr_rvv
    .type   strchr_rvv, @function
strchr_rvv:
    lbu     t0, 0(a0)
    andi    a1, a1, 255
    beq     t0, a1, .Lchr_done
    bnez    t0, strchr_rvv_bulk
    li      a0, 0
    ret
    .size   strchr_rvv, . - strchr_rvv

    .globl  strcpy_rvv
    .type   strcpy_rvv, @function
strcpy_rvv:
    lbu     t0, 0(a1)
    sb      t0, 0(a0)
    bnez    t0, strcpy_rvv_bulk
    ret
    .size   strcpy_rvv, . - strcpy_rvv

    .macro  copy_word_tail src, dst
    .irp off, 0, 16, 32, 48, 64, 80, 96, 112
    ld      a4, (\off+0)(\src)
    ld      a5, (\off+8)(\src)
    sd      a4, (\off+0)(\dst)
    sd      a5, (\off+8)(\dst)
    .endr
    .endm

    .macro  copy_with_fixed_prefix
    // A byte strip can run before the tail alignment test.
    li      a4, 128
    vsetvli zero, a4, e8, m8, ta, ma
    vle8.v  v0, (a1)
    vse8.v  v0, (a0)
    or      a4, a0, a1
    andi    a4, a4, 7
    addi    a1, a1, 128
    addi    a3, a0, 128
    andi    a2, a2, 63
    bnez    a4, .Lcopy_unaligned_tail
    copy_word_tail a1, a3
    bnez    a2, memcpy_rvv_remainder
    ret
    .endm

// void *memcpy_rvv(void *dst, const void *src, size_t n)
#ifdef VSTR_STABLE_LAYOUT
    .section .vstr_early.mem,"ax",@progbits
#endif
    .balign 64
    .globl  memcpy_rvv
    .type   memcpy_rvv, @function
memcpy_rvv:
    mv      a3, a0
    srli    a5, a2, 8
    beqz    a5, .Lcopy_small
    // Four whole blocks leave two vector blocks and two scalar blocks.
    srli    a5, a2, 6
    addi    a5, a5, -4
    bnez    a5, memcpy_rvv_bulk
    copy_with_fixed_prefix
#ifdef VSTR_STABLE_LAYOUT
    // Preserve the byte-loop and short-copy entry offsets.
    .org    memcpy_rvv + 126
#endif
.Lcopy_vec:
    vsetvli a4, a2, e8, m8, ta, ma
    vle8.v  v0, (a1)
    add     a1, a1, a4
    sub     a2, a2, a4
    vse8.v  v0, (a3)
    add     a3, a3, a4
    bnez    a2, .Lcopy_vec
    ret
.Lcopy_small:
    li      a4, 64
    bgtu    a2, a4, .Lcopy_vec
    or      a4, a0, a1
    andi    a4, a4, 7
    bnez    a4, .Lcopy_vec
    li      a4, 8
    bltu    a2, a4, .Lcopy_vec
.Lcopy_words:
    ld      a5, 0(a1)
    addi    a2, a2, -8
    sd      a5, 0(a3)
    beqz    a2, .Lcopy_done
    addi    a1, a1, 8
    addi    a3, a3, 8
    bgeu    a2, a4, .Lcopy_words
    j       .Lcopy_vec
.Lcopy_done:
    ret
    .size   memcpy_rvv, . - memcpy_rvv

// void *memmove_rvv(void *dst, const void *src, size_t n)
    .globl  memmove_rvv
    .type   memmove_rvv, @function
memmove_rvv:
    sub     t1, a0, a1
    bgeu    t1, a2, memcpy_rvv      // dst - src >= n (unsigned): a forward copy is safe
    add     t2, a0, a2              // overlapping with dst above src: copy backward
    add     t3, a1, a2
1:  vsetvli t0, a2, e8, m8, ta, ma
    sub     t2, t2, t0
    sub     t3, t3, t0
    vle8.v  v0, (t3)
    vse8.v  v0, (t2)
    sub     a2, a2, t0
    bnez    a2, 1b
    ret
    .size   memmove_rvv, . - memmove_rvv

// void *memcpy_m8_rvv(void *dst, const void *src, size_t n)
    .balign 64
    .globl  memcpy_m8_rvv
    .type   memcpy_m8_rvv, @function
memcpy_m8_rvv:
    srli    a5, a2, 6
    addi    a5, a5, -4
    bnez    a5, .Lm8_other
    copy_with_fixed_prefix
.Lcopy_unaligned_tail:
    addi    a2, a2, 128
    j       .Lcopy_vec
.Lm8_other:
    j       memcpy_rvv
    .size   memcpy_m8_rvv, . - memcpy_m8_rvv

    .type   memcpy_rvv_bulk, @function
memcpy_rvv_bulk:
    or      a4, a0, a1
    andi    a4, a4, 7
    bnez    a4, .Lcopy_vec
    // Convert the excess block count to bytes and include the first strip.
    slli    a5, a5, 6
    addi    a5, a5, 128
    andi    a2, a2, 63
.Lcopy_vbulk:
    vsetvli a4, a5, e8, m8, ta, ma
    vle8.v  v0, (a1)
    vse8.v  v0, (a3)
    add     a1, a1, a4
    sub     a5, a5, a4
    add     a3, a3, a4
    bnez    a5, .Lcopy_vbulk
    copy_word_tail a1, a3
    bnez    a2, memcpy_rvv_remainder
    ret
    .size   memcpy_rvv_bulk, . - memcpy_rvv_bulk

    .type   memcpy_rvv_remainder, @function
memcpy_rvv_remainder:
    addi    a1, a1, 128
    addi    a3, a3, 128
    li      a4, 8
    bgeu    a2, a4, .Lcopy_words
    // A short remainder can finish while the bulk store is posted.
1:  lbu     a5, 0(a1)
    sb      a5, 0(a3)
    addi    a1, a1, 1
    addi    a3, a3, 1
    addi    a2, a2, -1
    bnez    a2, 1b
    ret
    .size   memcpy_rvv_remainder, . - memcpy_rvv_remainder
#ifdef VSTR_STABLE_LAYOUT
    // Keep the following benchmark callbacks at their fixed addresses.
    .org    memcpy_m8_rvv + 264
#endif
