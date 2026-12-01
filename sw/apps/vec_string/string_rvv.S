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

// Vector memory routines use e8/m8.
// General copies up to 64 bytes use scalar code; comparisons through 32 bytes
// stay scalar, with an eight-byte prefix for longer inputs. Strings check
// bytes 0..64 before vector code. Vector string loads
// remain fault-only-first; each later scalar load follows a checked nonzero byte. The first vector chunk is at most 16 bytes, later chunks
// at most 64; this bounds speculative fault-only-first work at every VLEN.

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
    andi t0, a3, 7
    bnez t0, .Lset_byte
    li t0, 8
    bltu a2, t0, .Lset_byte
    andi t1, a1, 255
    slli t2, t1, 8
    or t1, t1, t2
    slli t2, t1, 16
    or t1, t1, t2
    slli t2, t1, 32
    or t1, t1, t2
.Lset_word:
    sd t1, 0(a3)
    addi a3, a3, 8
    addi a2, a2, -8
    bgeu a2, t0, .Lset_word
    beqz a2, .Lset_done
.Lset_byte:
    sb a1, 0(a3)
    addi a3, a3, 1
    addi a2, a2, -1
    bnez a2, .Lset_byte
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
    .rept 8
    lbu t2, 0(a0)
    lbu t3, 0(a1)
    bne t2, t3, .Lcmp_diff
    addi a2, a2, -1
    beqz a2, .Lcmp_equal
    addi a0, a0, 1
    addi a1, a1, 1
    .endr
    li t0, 24
    bgtu a2, t0, .Lcmp_vector
.Lcmp_short:
    .rept 8
    lbu t2, 0(a0)
    lbu t3, 0(a1)
    bne t2, t3, .Lcmp_diff
    addi a2, a2, -1
    beqz a2, .Lcmp_equal
    addi a0, a0, 1
    addi a1, a1, 1
    .endr
    j .Lcmp_short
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
    lbu t2, 0(a0)
    lbu t3, 0(a1)
.Lcmp_diff:
    sub a0, t2, t3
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
    .irp pos, 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63,64
    lbu t0, \pos(a1)
    sb t0, \pos(a0)
    beqz t0, .Lstrcopy_done
    .endr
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
