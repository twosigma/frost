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

#ifdef VSTR_STABLE_LAYOUT
    .section .vstr_early.memory,"ax",@progbits
#else
    .text
#endif
    .balign 64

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
    bgtu a2, t0, .Lset_large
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
// Keep fills through 256 bytes out of vector setup when words are aligned.
.Lset_large:
    li t0, 256
    bgtu a2, t0, .Lset_vector
    andi t0, a3, 7
    bnez t0, .Lset_vector
    andi a5, a1, 255
    slli t0, a5, 8
    or a5, a5, t0
    slli t0, a5, 16
    or a5, a5, t0
    slli t0, a5, 32
    or a5, a5, t0
    li t0, 32
.Lset_four:
    sd a5, 0(a3)
    sd a5, 8(a3)
    sd a5, 16(a3)
    sd a5, 24(a3)
    addi a3, a3, 32
    addi a2, a2, -32
    bgeu a2, t0, .Lset_four
    beqz a2, .Lset_done
    li t0, 8
    bltu a2, t0, .Lset_byte
    add a4, a3, a2
    andi a4, a4, -8
    j .Lset_word
    .size memset_rvv, . - memset_rvv
