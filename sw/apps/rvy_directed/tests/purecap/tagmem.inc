//    Copyright (c) 2026 John Goodacre.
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

// Routines shared by the tag round-trip programs (tagrt.S, tagsoak.S),
// included after TEST_END. A program's pattern generator describes one
// 16-byte granule at address a0 in
//   a3  the value a capability load must return there (tag and 128 bits)
//   a4  its kind: 0 a tagged capability (a3), 1 plain data (a3's two
//       doublewords, stored by SD), 2 an untagged capability (a3, by SY),
//       3 scrub: the capability a5 stored by SY, then byte a6 of the granule
//       overwritten with the low byte of a7 (a3 is the result, untagged)
//   a5  the capability stored (kinds 0 and 3)
//   a6, a7  the scrub's byte offset and value
// Registers the routines keep for the program: s0 mismatches, s2 the memory
// authority, s4 tagged values checked. The program defines TM_FLUSH_BASE
// and TM_FLUSH_BYTES (0 for no flush region) and TM_REPORTS.

    .text
    // tm_patch: a3 = a5 with byte a6 replaced by the low byte of a7, untagged.
    // Clobbers t0 to t5.
tm_patch:
    addi    t0, a5, 0
    yhir    t1, a5
    andi    t2, a6, 7
    slli    t2, t2, 3
    li      t3, 0xff
    sll     t3, t3, t2
    not     t3, t3
    andi    t4, a7, 0xff
    sll     t4, t4, t2
    li      t5, 8
    bgeu    a6, t5, 1f
    and     t0, t0, t3
    or      t0, t0, t4
    j       2f
1:  and     t1, t1, t3
    or      t1, t1, t4
2:  yhiw    a3, t0, t1
    ret

    // tm_put: store the granule at a0 as its kind says. Clobbers t0 to t3.
tm_put:
    yaddrw  t3, s2, a0
    li      t0, 1
    beq     a4, t0, 1f
    li      t0, 3
    beq     a4, t0, 2f
    sy      a3, 0(t3)
    ret
1:  addi    t0, a3, 0
    yhir    t1, a3
    sd      t0, 0(t3)
    sd      t1, 8(t3)
    ret
2:  sy      a5, 0(t3)
    // fall through
    // tm_put_byte: the scrub's byte store alone.
tm_put_byte:
    yaddrw  t3, s2, a0
    yadd    t2, t3, a6
    sb      a7, 0(t2)
    ret

    // tm_put_cap: store a5 at a0 by SY.
tm_put_cap:
    yaddrw  t3, s2, a0
    sy      a5, 0(t3)
    ret

    // tm_check_cap: check that a0 holds a5.
tm_check_cap:
    ymv     a3, a5
    // fall through
    // tm_check: load a0 by LY and compare with a3 (YEQ: tag and all bits);
    // s0 counts mismatches, s4 the tagged values expected. Clobbers t0 to t3.
tm_check:
    yaddrw  t3, s2, a0
    ly      t0, 0(t3)
    yeq     t1, t0, a3
    ytagr   t2, a3
    add     s4, s4, t2
    beqz    t1, tm_mismatch
    ret

    // tm_tagged: s0 counts the tagged granules at a0 (each is reported).
    // Clobbers t0 to t3.
tm_tagged:
    yaddrw  t3, s2, a0
    ly      t0, 0(t3)
    ytagr   t1, t0
    add     s0, s0, t1
    beqz    t1, 1f
    ymv     a3, zero
    j       tm_report
1:  ret

    // tm_flush: read one doubleword of each line of the flush region, which
    // is larger than twice the caches, so that every line written before
    // leaves them. Clobbers t0 to t3.
tm_flush:
    li      t0, TM_FLUSH_BASE
    li      t1, TM_FLUSH_BASE + TM_FLUSH_BYTES
    bgeu    t0, t1, 2f
1:  yaddrw  t3, s2, t0
    ld      t2, 0(t3)
    addi    t0, t0, 64
    bltu    t0, t1, 1b
2:  ret

    // tm_mismatch: count one, then report as tm_report.
tm_mismatch:
    addi    s0, s0, 1
    // fall through
    // tm_report: for the first TM_REPORTS reports, print
    //   "  MISMATCH <address> got=<tag> <high> <low> exp=<tag> <high> <low>"
    // for the value t0 loaded at a0 and the expected a3. Keeps a0 to a7.
tm_report:
    LABS    t3, tm_reports
    ld      t1, 0(t3)
    li      t2, TM_REPORTS
    bgeu    t1, t2, 9f
    addi    t1, t1, 1
    sd      t1, 0(t3)
    LABS    t3, tm_save
    sy      ra, 0(t3)
    sy      a0, 16(t3)
    sy      a1, 32(t3)
    sy      a2, 48(t3)
    sy      a3, 64(t3)
    sy      t0, 80(t3)
    LADDR   a0, tm_s_mismatch
    jal     ra, rvy_puts
    LABS    t3, tm_save
    ld      a0, 16(t3)
    jal     ra, rvy_puthex
    LADDR   a0, tm_s_got
    jal     ra, rvy_puts
    LABS    t3, tm_save
    ly      a0, 80(t3)
    jal     ra, tm_puthexcap
    LADDR   a0, tm_s_exp
    jal     ra, rvy_puts
    LABS    t3, tm_save
    ly      a0, 64(t3)
    jal     ra, tm_puthexcap
    li      a1, 10
    jal     ra, rvy_putc
    LABS    t3, tm_save
    ly      ra, 0(t3)
    ly      a0, 16(t3)
    ly      a1, 32(t3)
    ly      a2, 48(t3)
    ly      a3, 64(t3)
9:  ret

    // tm_puthexcap: print the capability a0 as "<tag> <high> <low>".
tm_puthexcap:
    LABS    t3, tm_save
    sy      ra, 96(t3)
    sy      a0, 112(t3)
    ytagr   a0, a0
    addi    a1, a0, '0'
    jal     ra, rvy_putc
    li      a1, ' '
    jal     ra, rvy_putc
    LABS    t3, tm_save
    ly      a0, 112(t3)
    yhir    a0, a0
    jal     ra, rvy_puthex
    li      a1, ' '
    jal     ra, rvy_putc
    LABS    t3, tm_save
    ly      a0, 112(t3)
    addi    a0, a0, 0
    jal     ra, rvy_puthex
    LABS    t3, tm_save
    ly      ra, 96(t3)
    ret

    // tm_reset_reports: allow TM_REPORTS more reports. Clobbers t0, t3.
tm_reset_reports:
    LABS    t3, tm_reports
    sd      zero, 0(t3)
    ret

    .section .rodata
tm_s_mismatch: .asciz "  MISMATCH "
tm_s_got:      .asciz " got="
tm_s_exp:      .asciz " exp="

    .bss
    .balign 16
tm_save:    .zero 128
tm_reports: .zero 16
