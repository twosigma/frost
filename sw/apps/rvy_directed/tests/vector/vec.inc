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

// Shared code of the vector programs: vector state, a data pattern in
// memory, and the comparison of a whole register group with what the
// program expects of it.
//
// A program includes rvy_test.h, then this file, opens with VEC_BEGIN and
// closes with VEC_END. VEC_VLEN is the vector length of the design and of the
// reference model it runs on (256 unless the program defines it first).
//
// Memory (cached DDR), each in its own page and written by the program
// before it is read:
//   VEC_DATA  the pattern: byte i holds (7 * i + 3) mod 256
//   VEC_RES   a register group stored by VEC_DUMP
//   VEC_REF   what the program expects in it (EXP_*)
// Registers, besides those of rvy_test.h: s1, s2 and s3 address the three
// areas (capabilities from gp in the purecap profile, integers in the
// hybrid one). The macros clobber a3, a4, a5, t0, t1, t2 and ra. A load under
// test loads into v8 to v15, and a store takes v16 up.

#ifndef VEC_VLEN
#define VEC_VLEN 256
#endif
#define VLENB (VEC_VLEN / 8)

#define VEC_DATA DDR_SCRATCH
#define VEC_RES (DDR_SCRATCH + 0x10000)
#define VEC_REF (DDR_SCRATCH + 0x20000)
#ifndef VEC_AREA
#define VEC_AREA 512
#endif
#define VEC_OLD 0xee                        /* what a register held before */
#define MSTATUS_VS (3 << 9)

.option arch, +v

// BASE reg, address: a base register for an address: the root capability in
// gp at that address (purecap), or the address (hybrid).
#ifdef RVY_PROFILE_PURECAP
#define BASE CAPAT
#else
.macro BASE reg, value
    li      \reg, \value
.endm
#endif

.macro VEC_BEGIN name
    TEST_BEGIN "\name"
    li      t2, MSTATUS_VS
    csrs    CSR_MSTATUS, t2
    csrr    a3, vlenb
    CHECK_EQ "vlenb", a3, VLENB
    BASE    s1, VEC_DATA
    BASE    s2, VEC_RES
    BASE    s3, VEC_REF
    PMV     a3, s1
    jal     ra, vec_pattern
.endm

// PATTERN base: write the pattern (VEC_AREA bytes) at a base register.
.macro PATTERN base
    PMV     a3, \base
    jal     ra, vec_pattern
.endm

// FILL base, value: VEC_AREA bytes of one value.
.macro FILL base, value
    PMV     a3, \base
    li      a4, \value
    jal     ra, vec_fill
.endm

// VOLD: v8 to v15 hold VEC_OLD in every byte. Changes vl and vtype.
.macro VOLD
    csrw    vstart, zero
    vsetvli t2, zero, e8, m8, tu, mu
    li      t2, VEC_OLD
    vmv.v.x v8, t2
.endm

// The expected register group: EXP_OLD, then EXP_COPY for each part loaded.
.macro EXP_OLD
    FILL    s3, VEC_OLD
.endm
// EXP_COPY to, src, from, len: bytes [from, from + len) of the area at base
// register src go to byte `to` of the expected group. No bytes for len 0.
.macro EXP_COPY to, src, from, len
    li      t2, \to
    li      t0, \from
    li      t1, \len
#ifdef RVY_PROFILE_PURECAP
    yadd    a3, s3, t2
    yadd    a4, \src, t0
#else
    add     a3, s3, t2
    add     a4, \src, t0
#endif
    mv      a5, t1
    jal     ra, vec_copy
.endm

// CHECK_GROUP name, regs: the first `regs` (1, 2, 4 or 8) registers from v8
// equal the expected group. A failure prints the index of the first byte
// that differs.
.macro CHECK_GROUP name, regs
    csrw    vstart, zero
    vs\regs\()r.v v8, (s2)
    CHECK_MEM "\name", s2, \regs * VLENB
.endm

// CHECK_MEM name, base, bytes: memory at a base register equals the
// expected group.
.macro CHECK_MEM name, base, bytes
    PMV     a3, \base
    PMV     a4, s3
    li      a5, \bytes
    jal     ra, vec_cmp
    CHECK_EQ "\name", a5, \bytes
.endm

// VFAULT name, cause, elem, insn: the vector instruction traps with the
// cause, mtval = the address in t4, mepc at the instruction and vstart = the
// element. vstart is cleared afterwards; VFAULT_KEEP leaves it for a
// restart.
.macro VFAULT_KEEP name, cause, elem, insn:vararg
    TRAP_ARM 801f
800: \insn
801: CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    LADDR   t5, 800b
    CHECK_RR "\name: mepc", s10, t5
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, \elem
.endm
.macro VFAULT name, cause, elem, insn:vararg
    VFAULT_KEEP "\name", \cause, \elem, \insn
    csrw    vstart, zero
.endm

// VOK name, insn: the vector instruction completes and vstart reads 0.
.macro VOK name, insn:vararg
    TRAP_ARM 802f
    \insn
802: CHECK_NO_TRAP "\name"
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, 0
.endm

.macro VEC_END
    j       vec_finish

    // vec_pattern: a3 = area. Clobbers a3, a4, a5, t0.
vec_pattern:
    li      a4, 3
    li      a5, VEC_AREA
941: sb     a4, 0(a3)
    PADDI   a3, a3, 1
    addi    a4, a4, 7
    addi    a5, a5, -1
    bnez    a5, 941b
    ret

    // vec_fill: a3 = area, a4 = byte. Clobbers a3, a5.
vec_fill:
    li      a5, VEC_AREA
942: sb     a4, 0(a3)
    PADDI   a3, a3, 1
    addi    a5, a5, -1
    bnez    a5, 942b
    ret

    // vec_copy: a3 = to, a4 = from, a5 = bytes. Clobbers a3, a4, a5, t0.
vec_copy:
    beqz    a5, 944f
943: lbu    t0, 0(a4)
    sb      t0, 0(a3)
    PADDI   a3, a3, 1
    PADDI   a4, a4, 1
    addi    a5, a5, -1
    bnez    a5, 943b
944: ret

    // vec_cmp: a3, a4 = areas, a5 = bytes; returns in a5 the index of the
    // first byte that differs, or the number of bytes. Clobbers a3, a4, t0,
    // t1, t2.
vec_cmp:
    li      t2, 0
945: beq    t2, a5, 946f
    lbu     t0, 0(a3)
    lbu     t1, 0(a4)
    bne     t0, t1, 946f
    PADDI   a3, a3, 1
    PADDI   a4, a4, 1
    addi    t2, t2, 1
    j       945b
946: mv     a5, t2
    ret

vec_finish:
    TEST_END
.endm
