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

// General copies and fills through 64 bytes use scalar code. Comparisons
// through 32 bytes stay scalar; longer inputs compare the first eight bytes
// before vector setup. Strings examine bytes 0..64 before vector code.
// Aligned strcpy probes page-contained words and stores whole words only
// after proving they contain no NUL. Its byte fallback stores through NUL.
// Vector string loads remain fault-only-first: the first strip is capped at
// 16 bytes and later strips at 64, independently of VLEN.

    .text

// void *memcpy_rvv(void *dst, const void *src, size_t n)
    .globl memcpy_rvv
    .type memcpy_rvv, @function
memcpy_rvv:
    addi t0, a2, -8
    bnez t0, .Lcopy_dispatch
    or t0, a0, a1
    andi t0, t0, 7
    bnez t0, .Lcopy_dispatch
    ld t0, 0(a1)
    sd t0, 0(a0)
    ret
.Lcopy_dispatch:
    li t0, 64
    bgtu a2, t0, memcpy_m8_rvv
    mv a3, a0
    beqz a2, .Lcopy_done
    // Naturally aligned words also make the eight-byte crossover inexpensive.
    or t0, a0, a1
    andi t0, t0, 7
    bnez t0, .Lcopy_byte
    li t0, 32
    bltu a2, t0, .Lcopy_words_tail
.Lcopy_four:
    ld t1, 0(a1)
    ld t2, 8(a1)
    ld t3, 16(a1)
    ld t4, 24(a1)
    sd t1, 0(a3)
    sd t2, 8(a3)
    sd t3, 16(a3)
    sd t4, 24(a3)
    addi a1, a1, 32
    addi a3, a3, 32
    addi a2, a2, -32
    bgeu a2, t0, .Lcopy_four
    beqz a2, .Lcopy_done
.Lcopy_words_tail:
    li t0, 8
    bltu a2, t0, .Lcopy_byte
.Lcopy_word:
    ld t1, 0(a1)
    sd t1, 0(a3)
    addi a1, a1, 8
    addi a3, a3, 8
    addi a2, a2, -8
    bgeu a2, t0, .Lcopy_word
    beqz a2, .Lcopy_done
.Lcopy_byte:
    lbu t1, 0(a1)
    sb t1, 0(a3)
    addi a1, a1, 1
    addi a3, a3, 1
    addi a2, a2, -1
    bnez a2, .Lcopy_byte
.Lcopy_done:
    ret
    // The explicit m8 benchmark bypasses scalar dispatch to retain its method.
    .globl memcpy_m8_rvv
    .type memcpy_m8_rvv, @function
memcpy_m8_rvv:
    // Launch the first load/store without a branch on the configured length.
    vsetvli t0, a2, e8, m8, ta, ma
    vle8.v v0, (a1)
    vse8.v v0, (a0)
    sub a2, a2, t0
    beqz a2, .Lcopy_done
    add a3, a0, t0
    add a1, a1, t0
.Lcopy_vector:
    vsetvli t0, a2, e8, m8, ta, ma
    vle8.v v0, (a1)
    vse8.v v0, (a3)
    sub a2, a2, t0
    beqz a2, .Lcopy_done
    add a1, a1, t0
    add a3, a3, t0
    j .Lcopy_vector
    .size memcpy_m8_rvv, . - memcpy_m8_rvv
    .size memcpy_rvv, . - memcpy_rvv

// void *memmove_rvv(void *dst, const void *src, size_t n)
    .globl memmove_rvv
    .type memmove_rvv, @function
memmove_rvv:
    beqz a2, .Lmove_done
    beq a0, a1, .Lmove_done
    sub t1, a0, a1
    bgeu t1, a2, memcpy_rvv
    add t2, a0, a2
    add t3, a1, a2
    li t0, 64
    bgtu a2, t0, .Lmove_vector
.Lmove_byte:
    addi t2, t2, -1
    addi t3, t3, -1
    lbu t1, 0(t3)
    sb t1, 0(t2)
    addi a2, a2, -1
    bnez a2, .Lmove_byte
.Lmove_done:
    ret
.Lmove_vector:
    vsetvli t0, a2, e8, m8, ta, ma
    sub t2, t2, t0
    sub t3, t3, t0
    vle8.v v0, (t3)
    vse8.v v0, (t2)
    sub a2, a2, t0
    bnez a2, .Lmove_vector
    ret
    .size memmove_rvv, . - memmove_rvv

// void *memset_rvv(void *dst, int c, size_t n)
    .globl memset_rvv
    .type memset_rvv, @function
memset_rvv:
    beqz a2, .Lset_done
    mv a3, a0
    li t0, 64
    bgtu a2, t0, .Lset_vector
    andi a4, a3, 7
    bnez a4, .Lset_byte
    li a4, 8
    bltu a2, a4, .Lset_byte
    andi a5, a1, 255
    slli a4, a5, 8
    or a5, a5, a4
    slli a4, a5, 16
    or a5, a5, a4
    slli a4, a5, 32
    or a5, a5, a4
    add a4, a3, a2
    andi a4, a4, -8
.Lset_word:
    sd a5, 0(a3)
    addi a3, a3, 8
    bne a3, a4, .Lset_word
    andi a2, a2, 7
    beqz a2, .Lset_done
.Lset_byte:
    sb a1, 0(a3)
    addi a3, a3, 1
    addi a2, a2, -1
    bnez a2, .Lset_byte
    j .Lset_done
    // Keep the established large-input block and later entries in place.
    .org memset_rvv + 78, 0
.Lset_done:
    ret
.Lset_vector:
    // Broadcast once at the first strip's vl; the tail reuses its prefix.
    vsetvli t0, a2, e8, m8, ta, ma
    vmv.v.x v0, a1
.Lset_strip:
    vse8.v v0, (a3)
    add a3, a3, t0
    sub a2, a2, t0
    beqz a2, .Lset_done
    bgeu a2, t0, .Lset_strip
    vsetvli t0, a2, e8, m8, ta, ma
    j .Lset_strip
    .size memset_rvv, . - memset_rvv

// int memcmp_rvv(const void *a, const void *b, size_t n)
    .globl memcmp_rvv
    .type memcmp_rvv, @function
memcmp_rvv:
    beqz a2, .Lcmp_equal
    lbu a3, 0(a0)
    lbu a4, 0(a1)
    beq a3, a4, .Lcmp_first_equal
    // A first-byte mismatch returns locally, before prefix dispatch.
    sub a0, a3, a4
    ret
.Lcmp_first_equal:
    addi t0, a2, -1
    beqz t0, .Lcmp_equal
    li t0, 8
    bltu a2, t0, .Lcmp_byte_setup
    or a5, a0, a1
    andi a5, a5, 7
    bnez a5, .Lcmp_byte_setup
.Lcmp_words:
    ld a3, 0(a0)
    ld a4, 0(a1)
    bne a3, a4, .Lcmp_word_diff
    addi a0, a0, 8
    addi a1, a1, 8
    addi a2, a2, -8
    beqz a2, .Lcmp_equal
    li t0, 24
    bgtu a2, t0, .Lcmp_vector
    li t0, 8
    bgeu a2, t0, .Lcmp_words
    j .Lcmp_byte_setup
.Lcmp_word_diff:
    // Select the first differing byte without reading beyond either word.
    xor t0, a3, a4
    slli a5, t0, 32
    bnez a5, .Lcmp_low_half
    srli t0, t0, 32
    srli a3, a3, 32
    srli a4, a4, 32
.Lcmp_low_half:
    slli a5, t0, 48
    bnez a5, .Lcmp_low_pair
    srli t0, t0, 16
    srli a3, a3, 16
    srli a4, a4, 16
.Lcmp_low_pair:
    andi a5, t0, 255
    bnez a5, .Lcmp_word_bytes
    srli a3, a3, 8
    srli a4, a4, 8
.Lcmp_word_bytes:
    andi a3, a3, 255
    andi a4, a4, 255
    sub a0, a3, a4
    ret
.Lcmp_byte_setup:
    li t0, 32
    bgtu a2, t0, .Lcmp_byte_prefix
    mv t0, a2
    j .Lcmp_bytes
.Lcmp_byte_prefix:
    li t0, 8
.Lcmp_bytes:
    lbu a3, 0(a0)
    lbu a4, 0(a1)
    bne a3, a4, .Lcmp_diff
    addi a0, a0, 1
    addi a1, a1, 1
    addi a2, a2, -1
    addi t0, t0, -1
    bnez t0, .Lcmp_bytes
    beqz a2, .Lcmp_equal
    j .Lcmp_vector
    .org memcmp_rvv + 342, 0
.Lcmp_vector:
    vsetvli t0, a2, e8, m8, ta, ma
    vle8.v v0, (a0)
    vle8.v v8, (a1)
    vmsne.vv v16, v0, v8
    vfirst.m t1, v16
    bgez t1, .Lcmp_found
    add a0, a0, t0
    add a1, a1, t0
    sub a2, a2, t0
    bnez a2, .Lcmp_vector
.Lcmp_equal:
    li a0, 0
    ret
.Lcmp_found:
    add a0, a0, t1
    add a1, a1, t1
    lbu a3, 0(a0)
    lbu a4, 0(a1)
.Lcmp_diff:
    sub a0, a3, a4
    ret
    .size memcmp_rvv, . - memcmp_rvv

// size_t strlen_rvv(const char *s)
    .globl strlen_rvv
    .type strlen_rvv, @function
strlen_rvv:
    lbu t0, 0(a0)
    bnez t0, .Llen_nonempty
    li a0, 0
    ret
.Llen_nonempty:
    .irp pos, 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63,64
    lbu t0, \pos(a0)
    beqz t0, .Llen_scalar_\pos
    .endr
    addi a3, a0, 65
    vsetivli zero, 16, e8, m8, ta, ma
.Llen_load:
    vle8ff.v v8, (a3)
    csrr t1, vl
    vmseq.vi v0, v8, 0
    vfirst.m t2, v0
    bgez t2, .Llen_found
    add a3, a3, t1
    li t0, 64
    vsetvli t0, t0, e8, m8, ta, ma
    j .Llen_load
.Llen_found:
    add a3, a3, t2
    sub a0, a3, a0
    ret
    .irp pos, 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63,64
.Llen_scalar_\pos:
    li a0, \pos
    ret
    .endr
    .size strlen_rvv, . - strlen_rvv

// char *strchr_rvv(const char *s, int c), including unsigned-char conversion.
    .globl strchr_rvv
    .type strchr_rvv, @function
strchr_rvv:
    andi a1, a1, 0xff
    .irp pos, 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63,64
    lbu t0, \pos(a0)
    beq t0, a1, .Lchr_scalar_\pos
    beqz t0, .Lchr_miss
    .endr
    addi a0, a0, 65
    vsetivli zero, 16, e8, m8, ta, ma
.Lchr_load:
    vle8ff.v v8, (a0)
    csrr t1, vl
    vmseq.vx v16, v8, a1
    vmseq.vi v17, v8, 0
    vmor.mm v18, v16, v17
    vfirst.m t2, v18
    bgez t2, .Lchr_found
    add a0, a0, t1
    li t0, 64
    vsetvli t0, t0, e8, m8, ta, ma
    j .Lchr_load
.Lchr_found:
    add a0, a0, t2
    lbu t3, 0(a0)
    beq t3, a1, .Lchr_done
.Lchr_miss:
    li a0, 0
.Lchr_done:
    ret
    .irp pos, 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63,64
.Lchr_scalar_\pos:
    addi a0, a0, \pos
    ret
    .endr
    .size strchr_rvv, . - strchr_rvv

// char *strcpy_rvv(char *dst, const char *src)
    .globl strcpy_rvv
    .type strcpy_rvv, @function
strcpy_rvv:
    lbu a4, 0(a1)
    bnez a4, .Lstrcopy_nonempty
    sb zero, 0(a0)
    ret
.Lstrcopy_nonempty:
    or a2, a0, a1
    andi a2, a2, 7
    bnez a2, .Lstrcopy_byte_prefix
    mv a3, a0
    addi a6, a1, 64
    li a4, 257
    slli a5, a4, 16
    or a4, a4, a5
    slli a5, a4, 32
    or a4, a4, a5
    slli a5, a4, 7
.Lstrcopy_word_prefix:
    ld a2, 0(a1)
    sub t0, a2, a4
    not t1, a2
    and t0, t0, t1
    and t0, t0, a5
    bnez t0, .Lstrcopy_word_tail
    sd a2, 0(a3)
    addi a1, a1, 8
    addi a3, a3, 8
    bne a1, a6, .Lstrcopy_word_prefix
    lbu a2, 0(a1)
    sb a2, 0(a3)
    beqz a2, .Lstrcopy_word_done
    addi a1, a1, -64
    j .Lstrcopy_vector_setup
.Lstrcopy_word_tail:
    lbu a2, 0(a1)
    sb a2, 0(a3)
    bnez a2, .Lstrcopy_word_tail_more
.Lstrcopy_word_done:
    ret
.Lstrcopy_word_tail_more:
    addi a1, a1, 1
    addi a3, a3, 1
    j .Lstrcopy_word_tail
.Lstrcopy_byte_prefix:
    .irp pos, 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
    lbu a2, \pos(a1)
    sb a2, \pos(a0)
    beqz a2, .Lstrcopy_byte_done_0
    .endr
    j .Lstrcopy_byte_next_0
.Lstrcopy_byte_done_0:
    ret
.Lstrcopy_byte_next_0:
    .irp pos, 16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    lbu a2, \pos(a1)
    sb a2, \pos(a0)
    beqz a2, .Lstrcopy_byte_done_1
    .endr
    j .Lstrcopy_byte_next_1
.Lstrcopy_byte_done_1:
    ret
.Lstrcopy_byte_next_1:
    .irp pos, 32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47
    lbu a2, \pos(a1)
    sb a2, \pos(a0)
    beqz a2, .Lstrcopy_byte_done_2
    .endr
    j .Lstrcopy_byte_next_2
.Lstrcopy_byte_done_2:
    ret
.Lstrcopy_byte_next_2:
    .irp pos, 48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63
    lbu a2, \pos(a1)
    sb a2, \pos(a0)
    beqz a2, .Lstrcopy_byte_done_3
    .endr
    j .Lstrcopy_byte_next_3
.Lstrcopy_byte_done_3:
    ret
.Lstrcopy_byte_next_3:
    lbu a2, 64(a1)
    sb a2, 64(a0)
    bnez a2, .Lstrcopy_vector_setup
    ret
    .org strcpy_rvv + 780, 0
.Lstrcopy_vector_setup:
    addi a3, a0, 65
    addi a1, a1, 65
    vsetivli zero, 16, e8, m8, ta, ma
.Lstrcopy_load:
    vle8ff.v v8, (a1)
    csrr t1, vl
    vmseq.vi v16, v8, 0
    vfirst.m t2, v16
    bgez t2, .Lstrcopy_found
    vse8.v v8, (a3)
    add a1, a1, t1
    add a3, a3, t1
    li t0, 64
    vsetvli t0, t0, e8, m8, ta, ma
    j .Lstrcopy_load
.Lstrcopy_found:
    addi t2, t2, 1
    vsetvli zero, t2, e8, m8, ta, ma
    vse8.v v8, (a3)
.Lstrcopy_done:
    ret
    .size strcpy_rvv, . - strcpy_rvv
