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

// Byte transfers and scans for callers with vector state enabled.
// RV64V, Zbb, little endian. A vector scan stops at the next 4 KiB
// boundary before testing whether it can advance into another page.
    .text

    .macro  entry name
    .p2align 2
    .globl  rvv_\name
    .type   rvv_\name, @function
rvv_\name:
    .endm
    .macro  finish name
    .size   rvv_\name, . - rvv_\name
    .endm

    // The difference of two flat addresses selects a backward copy
    // only if a forward copy would overwrite unread source bytes.
    entry memmove
    sub     t0, a0, a1
    beqz    t0, 2f
    bgeu    t0, a2, rvv_memcpy
    add     t1, a0, a2
    add     t2, a1, a2
    or      t0, t1, t2
    andi    t0, t0, 7
    bnez    t0, .Lbackward_bytes
    li      t0, 8
    bltu    a2, t0, .Lbackward_bytes
.Lbackward_word:
    ld      t3, -8(t2)
    addi    t1, t1, -8
    sd      t3, (t1)
    addi    t2, t2, -8
    addi    a2, a2, -8
    bgeu    a2, t0, .Lbackward_word
    beqz    a2, 2f
.Lbackward_bytes:
    li      t0, 24
    bgeu    a2, t0, 1f
.Lbackward_byte:
    lbu     t3, -1(t2)
    addi    t1, t1, -1
    sb      t3, (t1)
    addi    t2, t2, -1
    addi    a2, a2, -1
    bnez    a2, .Lbackward_byte
    ret
1:  vsetvli t0, a2, e8, m8, ta, ma
    sub     t1, t1, t0
    sub     t2, t2, t0
    vle8.v  v0, (t2)
    vse8.v  v0, (t1)
    sub     a2, a2, t0
    bnez    a2, 1b
2:  ret
    finish memmove

    entry memcpy
    or      a4, a0, a1
    li      t1, 8
    mv      a3, a0
    bgeu    a2, t1, .Lcopy_many
    // With fewer than eight bytes, use a halfword or word only if
    // the two pointers and the size all permit a single transfer.
    li      a5, 4
    bne     a2, a5, 1f
    andi    a5, a4, 3
    bnez    a5, .Lcopy_bytes
    lw      a3, (a1)
    sw      a3, (a0)
    ret
1:  li      a5, 2
    bne     a2, a5, .Lcopy_bytes
    andi    a5, a4, 1
    bnez    a5, .Lcopy_bytes
    lh      a3, (a1)
    sh      a3, (a0)
    ret
.Lcopy_many:
    andi    a4, a4, 7
    bnez    a4, .Lcopy_unaligned
.Lcopy_aligned:
    li      t2, 64
    bltu    a2, t2, .Lcopy_words
.Lcopy_line:
    .irp    off, 0, 16, 32, 48
    ld      t3, \off(a1)
    ld      t4, (\off+8)(a1)
    sd      t3, \off(a3)
    sd      t4, (\off+8)(a3)
    .endr
    addi    a2, a2, -64
    addi    a1, a1, 64
    addi    a3, a3, 64
    bgeu    a2, t2, .Lcopy_line
    bltu    a2, t1, .Lcopy_bytes
.Lcopy_words:
    ld      t3, (a1)
    sd      t3, (a3)
    addi    a2, a2, -8
    addi    a1, a1, 8
    addi    a3, a3, 8
    bgeu    a2, t1, .Lcopy_words
.Lcopy_bytes:
    beqz    a2, .Lcopy_done
1:  lbu     t3, (a1)
    sb      t3, (a3)
    addi    a1, a1, 1
    addi    a3, a3, 1
    addi    a2, a2, -1
    bnez    a2, 1b
.Lcopy_done:
    ret
.Lcopy_unaligned:
    li      t2, 24
    bltu    a2, t2, .Lcopy_bytes
    xor     t0, a3, a1
    andi    t0, t0, 7
    bnez    t0, .Lcopy_vector
    // Congruent addresses need at most seven head bytes.
1:  lbu     t3, (a1)
    sb      t3, (a3)
    addi    a1, a1, 1
    addi    a3, a3, 1
    addi    a2, a2, -1
    andi    t0, a3, 7
    bnez    t0, 1b
    j       .Lcopy_aligned
.Lcopy_vector:
    vsetvli t0, a2, e8, m8, ta, ma
    vle8.v  v0, (a1)
    add     a1, a1, t0
    sub     a2, a2, t0
    vse8.v  v0, (a3)
    add     a3, a3, t0
    bnez    a2, .Lcopy_vector
    ret
    finish memcpy

    entry memset
    mv      a3, a0
    beqz    a2, .Lfill_done
    li      t0, 8
    bltu    a2, t0, .Lfill_bytes
    andi    t1, a0, 7
    bnez    t1, .Lfill_unaligned
.Lfill_aligned:
    andi    t1, a1, 255
    li      t2, 0x0101010101010101
    mul     t1, t1, t2
    li      t2, 64
    bltu    a2, t2, .Lfill_words
.Lfill_line:
    .irp    off, 0, 8, 16, 24, 32, 40, 48, 56
    sd      t1, \off(a3)
    .endr
    addi    a2, a2, -64
    addi    a3, a3, 64
    bgeu    a2, t2, .Lfill_line
    bltu    a2, t0, .Lfill_tail
.Lfill_words:
    sd      t1, (a3)
    addi    a2, a2, -8
    addi    a3, a3, 8
    bgeu    a2, t0, .Lfill_words
.Lfill_tail:
    beqz    a2, .Lfill_done
.Lfill_bytes:
    sb      a1, (a3)
    addi    a3, a3, 1
    addi    a2, a2, -1
    bnez    a2, .Lfill_bytes
.Lfill_done:
    ret
    // One byte group covers both ends of a short unaligned fill.
.Lfill_unaligned:
    li      t2, 16
    bltu    a2, t2, .Lfill_bytes
    li      t2, 128
    bgtu    a2, t2, 1f
    vsetvli zero, a2, e8, m8, ta, ma
    vmv.v.x v0, a1
    vse8.v  v0, (a3)
    ret
1:  sb      a1, (a3)
    addi    a3, a3, 1
    addi    a2, a2, -1
    andi    t1, a3, 7
    bnez    t1, 1b
    j       .Lfill_aligned
    finish memset

    .macro  page_left rd, ptr
    slli    \rd, \ptr, 52
    srli    \rd, \rd, 52
    sub     \rd, t6, \rd
    .endm

    entry strlen
    li      a1, -1
    finish strlen
    entry strnlen
    mv      a2, a0
    li      t3, 8
    bltu    a1, t3, .Llen_tail
    li      t4, -1
    andi    t0, a0, 7
    beqz    t0, .Llen_aligned
.Llen_byte:
    lbu     t0, (a2)
    beqz    t0, .Llen_done
    addi    a1, a1, -1
    addi    a2, a2, 1
    bltu    a1, t3, .Llen_tail
    andi    t0, a2, 7
    bnez    t0, .Llen_byte
.Llen_aligned:
    li      t5, 32
    bltu    a1, t5, .Llen_words
    bltz    a1, .Llen_line
    li      t0, 256
    bltu    a1, t0, .Llen_line
    // A large bound need not mean a long string. Check one aligned
    // word before reading vlenb or issuing a page-limited load.
    ld      t0, (a2)
    orc.b   t0, t0
    bne     t0, t4, .Llen_hit0
    csrr    t0, vlenb
    li      t1, 64
    bgeu    t0, t1, .Llen_vector
.Llen_line:
    .irp    offset,0,8,16,24
    ld      t0, \offset(a2)
    orc.b   t0, t0
    bne     t0, t4, .Llen_hit\offset
    .endr
    addi    a2, a2, 32
    addi    a1, a1, -32
    bgeu    a1, t5, .Llen_line
    bltu    a1, t3, .Llen_tail
.Llen_words:
    ld      t0, (a2)
    orc.b   t0, t0
    bne     t0, t4, .Llen_hit0
    addi    a2, a2, 8
    addi    a1, a1, -8
    bgeu    a1, t3, .Llen_words
.Llen_tail:
    beqz    a1, .Llen_done
1:  lbu     a3, (a2)
    beqz    a3, .Llen_done
    addi    a1, a1, -1
    addi    a2, a2, 1
    bnez    a1, 1b
.Llen_done:
    sub     a0, a2, a0
    ret
.Llen_hit24:
    addi    a2, a2, 8
.Llen_hit16:
    addi    a2, a2, 8
.Llen_hit8:
    addi    a2, a2, 8
.Llen_hit0:
    not     t0, t0
    ctz     t0, t0
    srli    t1, t0, 3
.Llen_found:
    add     a2, a2, t1
    j       .Llen_done
.Llen_vector:
    li      t6, 4096
1:  page_left t2, a2
    minu    t2, t2, a1
    vsetvli t0, t2, e8, m8, ta, ma
    vle8.v  v8, (a2)
    vmseq.vi v0, v8, 0
    vfirst.m t1, v0
    bgez    t1, .Llen_found
    add     a2, a2, t0
    sub     a1, a1, t0
    bnez    a1, 1b
    j       .Llen_done
    finish strnlen

    // A mismatch or the first string's NUL ends a string comparison.
    // A NUL in the second string alone is already a mismatch.
    entry strcmp
    li      a2, -1
    finish strcmp

    .macro cmp_word off, string, target
    ld      t1, \off(a0)
    ld      t2, \off(a1)
    xor     t0, t1, t2
    .if \string
    orc.b   t5, t1
    orn     t0, t0, t5
    .endif
    bnez    t0, \target
    .endm

    .macro compare name, string
    entry \name
    beqz    a2, .Lequal\@
    lbu     t1, (a0)
    lbu     t2, (a1)
    bne     t1, t2, .Ldiff\@
    .if \string
    beqz    t1, .Lequal\@
    .endif
    li      t3, 8
    bltu    a2, t3, .Lbytes\@
    or      t0, a0, a1
    andi    t0, t0, 7
    bnez    t0, .Lunaligned\@
    li      t4, 32
    bltu    a2, t4, .Lwords\@
    .if \string
    bltz    a2, .Lline\@
    li      t0, 512
    bltu    a2, t0, .Lline\@
    csrr    t0, vlenb
    li      t1, 64
    bgeu    t0, t1, .Lwide\@
    .endif
.Lline\@:
    .irp    offset,0,8,16,24
    cmp_word \offset,\string,.Lword_diff\@
    .endr
    addi    a0, a0, 32
    addi    a1, a1, 32
    addi    a2, a2, -32
    bgeu    a2, t4, .Lline\@
    beqz    a2, .Lequal\@
    bltu    a2, t3, .Lbytes\@
.Lwords\@:
    cmp_word 0,\string,.Lword_diff\@
    addi    a0, a0, 8
    addi    a1, a1, 8
    addi    a2, a2, -8
    bgeu    a2, t3, .Lwords\@
    beqz    a2, .Lequal\@
    j       .Lbytes\@
.Lunaligned\@:
    li      t0, 24
    bltu    a2, t0, .Lbytes\@
.Lwide\@:
    li      t6, 4096
.Lstrip\@:
    page_left t1, a0
    page_left t2, a1
    minu    t2, t2, t1
    minu    t2, t2, a2
    vsetvli t0, t2, e8, m8, ta, ma
    vle8.v  v8, (a0)
    vle8.v  v16, (a1)
    vmsne.vv v0, v8, v16
    .if \string
    vmseq.vi v1, v8, 0
    vmor.mm v0, v0, v1
    .endif
    vfirst.m t1, v0
    bgez    t1, .Lmismatch\@
    add     a0, a0, t0
    add     a1, a1, t0
    sub     a2, a2, t0
    bnez    a2, .Lstrip\@
.Lequal\@:
    li      a0, 0
    ret
.Lbytes\@:
    lbu     t1, (a0)
    lbu     t2, (a1)
    bne     t1, t2, .Ldiff\@
    .if \string
    beqz    t1, .Lequal\@
    .endif
    addi    a0, a0, 1
    addi    a1, a1, 1
    addi    a2, a2, -1
    bnez    a2, .Lbytes\@
    j       .Lequal\@
.Lword_diff\@:
    ctz     t0, t0
    andi    t0, t0, -8
    srl     t1, t1, t0
    srl     t2, t2, t0
    andi    t1, t1, 255
    andi    t2, t2, 255
    j       .Ldiff\@
.Lmismatch\@:
    add     a0, a0, t1
    add     a1, a1, t1
    lbu     t1, (a0)
    lbu     t2, (a1)
.Ldiff\@:
    sub     a0, t1, t2
    ret
    finish \name
    .endm
    compare strncmp, 1
    compare memcmp, 0

    // The byte-search mask has a zero byte at each match. Include
    // terminators when searching a string, even for nonzero targets.
    .macro search name, string
    entry \name
    .if \string
    li      a2, -1
    .else
    beqz    a2, .Lmiss\@
    .endif
    andi    a1, a1, 255
    lbu     t0, (a0)
    beq     t0, a1, .Lhit\@
    .if \string
    beqz    t0, .Lmiss\@
    .endif
    li      t3, 8
    bltu    a2, t3, .Lshort\@
    andi    t0, a0, 7
    bnez    t0, .Lvector\@
    li      t4, 0x0101010101010101
    mul     t4, t4, a1
    li      t5, 8
    li      t6, -1
.Lwords\@:
    ld      t0, (a0)
    xor     t1, t0, t4
    orc.b   t1, t1
    .if \string
    orc.b   t0, t0
    and     t1, t1, t0
    .endif
    bne     t1, t6, .Lword_hit\@
    addi    a0, a0, 8
    addi    a2, a2, -8
    addi    t5, t5, -1
    beqz    a2, .Lmiss\@
    bltu    a2, t3, .Lshort\@
    bnez    t5, .Lwords\@
.Lvector\@:
    li      t6, 4096
.Lstrip\@:
    page_left t2, a0
    minu    t2, t2, a2
    vsetvli t0, t2, e8, m8, ta, ma
    vle8.v  v8, (a0)
    vmseq.vx v0, v8, a1
    .if \string
    vmseq.vi v1, v8, 0
    vmor.mm v0, v0, v1
    .endif
    vfirst.m t1, v0
    bgez    t1, .Lfound\@
    add     a0, a0, t0
    sub     a2, a2, t0
    bnez    a2, .Lstrip\@
.Lmiss\@:
    li      a0, 0
.Lhit\@:
    ret
.Lshort\@:
    lbu     t0, (a0)
    beq     t0, a1, .Lhit\@
    addi    a0, a0, 1
    addi    a2, a2, -1
    bnez    a2, .Lshort\@
    j       .Lmiss\@
.Lword_hit\@:
    not     t1, t1
    ctz     t1, t1
    srli    t1, t1, 3
.Lfound\@:
    add     a0, a0, t1
    .if \string
    lbu     t0, (a0)
    bne     t0, a1, .Lmiss\@
    .endif
    ret
    finish \name
    .endm
    search strchr, 1
    search memchr, 0

    // cap each reverse-search chunk at 256 bytes so vid.v cannot wrap
    // its 8-bit indices, including at VLEN greater than 256.
    entry memrchr
    beqz    a2, .Lreverse_miss
    andi    a1, a1, 255
    add     a0, a0, a2
    li      t3, 32
    bgeu    a2, t3, .Lreverse_wide
1:  addi    a0, a0, -1
    lbu     t0, (a0)
    addi    a2, a2, -1
    beq     t0, a1, .Lreverse_return
    bnez    a2, 1b
.Lreverse_miss:
    li      a0, 0
.Lreverse_return:
    ret
.Lreverse_wide:
    addi    t0, a0, -1
    lbu     t1, (t0)
    beq     t1, a1, .Lreverse_last
    li      t3, 256
2:  addi    t2, a0, -1
    slli    t2, t2, 52
    srli    t2, t2, 52
    addi    t2, t2, 1
    minu    t2, t2, a2
    minu    t2, t2, t3
    vsetvli t0, t2, e8, m8, ta, ma
    sub     a0, a0, t0
    vle8.v  v8, (a0)
    vmseq.vx v0, v8, a1
    vfirst.m t1, v0
    bgez    t1, .Lreverse_found
    sub     a2, a2, t0
    bnez    a2, 2b
    j       .Lreverse_miss
.Lreverse_last:
    mv      a0, t0
    ret
.Lreverse_found:
    vid.v   v16
    vmv.s.x v1, zero
    vredmaxu.vs v1, v16, v1, v0.t
    vmv.x.s t0, v1
    andi    t0, t0, 255
    add     a0, a0, t0
    ret
    finish memrchr

    // Search for candidate starts in address order. Only take a second
    // byte after matching a nonzero first byte. Resume one byte later
    // on a mismatch to allow overlapping occurrences of the prefix.
    entry strstr
    lbu     t0, (a1)
    beqz    t0, 4f
    lbu     t1, 1(a1)
    bnez    t1, 1f
    mv      a1, t0
    tail    rvv_strchr
1:  addi    sp, sp, -48
    sd      ra, 40(sp)
    sd      s0, 32(sp)
    sd      s1, 24(sp)
    sd      s2, 16(sp)
    sd      s3, 8(sp)
    sd      s4, 0(sp)
    mv      s0, a0
    mv      s1, a1
    mv      s2, t0
    mv      s3, t1
    li      s4, 0
2:  mv      a0, s0
    mv      a1, s2
    call    rvv_strchr
    beqz    a0, 3f
    mv      s0, a0
    lbu     t0, 1(s0)
    bne     t0, s3, 5f
    bnez    s4, 6f
    addi    a0, s1, 2
    call    rvv_strlen
    mv      s4, a0
    beqz    s4, 7f
6:  addi    a0, s0, 2
    addi    a1, s1, 2
    mv      a2, s4
    call    rvv_strncmp
    beqz    a0, 7f
5:  addi    s0, s0, 1
    j       2b
7:  mv      a0, s0
3:  ld      ra, 40(sp)
    ld      s0, 32(sp)
    ld      s1, 24(sp)
    ld      s2, 16(sp)
    ld      s3, 8(sp)
    ld      s4, 0(sp)
    addi    sp, sp, 48
4:  ret
    finish strstr

    .purgem entry
    .purgem finish
    .purgem cmp_word
    .purgem compare
    .purgem search
    .purgem page_left
