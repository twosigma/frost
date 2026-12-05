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

// Cache-block operations: the authority of CBO.CLEAN, CBO.FLUSH, CBO.INVAL
// and CBO.ZERO over their 64-byte block (one byte in bounds for clean and
// flush, every byte for inval, also when CSR state executes it as a flush,
// and for zero; R and W, or W for zero), cause 34 with cs1's address,
// CBO.ZERO clearing the tags of its block in DDR and low RAM, clean, flush
// and the invalidate of a clean line keeping a capability, cbo.inval of a
// dirty line writing it back (RVY builds execute cbo.inval as cbo.flush, so
// a write of 11 to menvcfg.CBIE or senvcfg.CBIE reads back 01), base x0
// (reserved), and the ASR permission cbo.inval needs.
#include "rvy_test.h"

// cbo.<op> (x<reg>): funct12 0 inval, 1 clean, 2 flush, 4 zero.
#define F_INVAL 0
#define F_CLEAN 1
#define F_FLUSH 2
#define F_ZERO  4
#define CBO_BITS(f, r) (((f) << 20) | ((r) << 15) | 0x200f)
.macro CBO f, r
    .4byte  CBO_BITS(\f, \r)
.endm
#define A6 16

#define ENVCFG_CBIE_FLUSH (1 << 4)
#define ENVCFG_CBIE_MASK  (3 << 4)
#define ENVCFG_CBCFE      (1 << 6)
#define ENVCFG_CBZE       (1 << 7)

// A faulting operation: cause 34, mtval = the address in a6, mepc at it.
.macro CBO_FAULT name, f
    TRAP_ARM 801f
800: CBO \f, A6
801: CHECK_TRAP "\name", CAUSE_CHERI_STORE
    CHECK_TVAL_R "\name", a6
    LADDR   t5, 800b
    CHECK_RR "\name: mepc", s10, t5
.endm
.macro CBO_OK name, f
    TRAP_ARM 801f
    CBO \f, A6
801: CHECK_NO_TRAP "\name"
.endm

// CHECK_TAG name, value, cap, offset: the tag of the granule at cap+offset.
.macro CHECK_TAG name, value, cap, offset
    ly      a3, \offset(\cap)
    ytagr   s0, a3
    CHECK_EQ "\name", s0, \value
.endm

    TEST_BEGIN "cbo: cache-block operations, authority and tags"

    MKCAP   s1, DDR_SCRATCH, 0x100         // a capability to store
    MKCAP   s2, DDR_SCRATCH2, 0x100        // DDR: four 64-byte blocks
    LABS    s3, ram_blocks                 // low RAM: three blocks
    li      t0, 0xc0
    ybndsw  s3, s3, t0

    // CBO.ZERO clears the tags and data of its block, DDR, line in the L1D.
    sy      s1, 0x30(s2)
    sy      s1, 0x40(s2)
    sy      s1, 0x50(s2)
    sy      s1, 0x60(s2)
    sy      s1, 0x70(s2)
    sy      s1, 0x80(s2)
    yaddi   a6, s2, 0x48                   // cs1 inside the block, not at its base
    CBO_OK  "cbo.zero ddr", F_ZERO
    CHECK_TAG "cbo.zero ddr: granule 0 tag", 0, s2, 0x40
    CHECK_TAG "cbo.zero ddr: granule 1 tag", 0, s2, 0x50
    CHECK_TAG "cbo.zero ddr: granule 2 tag", 0, s2, 0x60
    CHECK_TAG "cbo.zero ddr: granule 3 tag", 0, s2, 0x70
    ld      a4, 0x48(s2)
    CHECK_EQ "cbo.zero ddr: data", a4, 0
    ld      a4, 0x78(s2)
    CHECK_EQ "cbo.zero ddr: last dword", a4, 0
    CHECK_TAG "cbo.zero ddr: block below keeps its tag", 1, s2, 0x30
    CHECK_TAG "cbo.zero ddr: block above keeps its tag", 1, s2, 0x80
    // The same after the block has left the caches.
    sy      s1, 0x40(s2)
    sy      s1, 0x70(s2)
    CBO_OK  "cbo.flush before zero", F_FLUSH
    CBO_OK  "cbo.zero ddr after flush", F_ZERO
    CHECK_TAG "cbo.zero after flush: granule 0 tag", 0, s2, 0x40
    CHECK_TAG "cbo.zero after flush: granule 3 tag", 0, s2, 0x70
    // Low RAM.
    sy      s1, 0x30(s3)
    sy      s1, 0x40(s3)
    sy      s1, 0x50(s3)
    sy      s1, 0x60(s3)
    sy      s1, 0x70(s3)
    sy      s1, 0x80(s3)
    yaddi   a6, s3, 0x40
    CBO_OK  "cbo.zero low ram", F_ZERO
    CHECK_TAG "cbo.zero low ram: granule 0 tag", 0, s3, 0x40
    CHECK_TAG "cbo.zero low ram: granule 1 tag", 0, s3, 0x50
    CHECK_TAG "cbo.zero low ram: granule 2 tag", 0, s3, 0x60
    CHECK_TAG "cbo.zero low ram: granule 3 tag", 0, s3, 0x70
    ld      a4, 0x60(s3)
    CHECK_EQ "cbo.zero low ram: data", a4, 0
    CHECK_TAG "cbo.zero low ram: block below keeps its tag", 1, s3, 0x30
    CHECK_TAG "cbo.zero low ram: block above keeps its tag", 1, s3, 0x80

    // Clean, flush and the invalidate of a clean line keep a capability.
    sy      s1, 0x90(s2)
    yaddi   a6, s2, 0x80
    CBO_OK  "cbo.clean", F_CLEAN
    ly      a3, 0x90(s2)
    yeq     s0, a3, s1
    CHECK_EQ "cbo.clean keeps the capability", s0, 1
    CBO_OK  "cbo.flush", F_FLUSH
    ly      a3, 0x90(s2)
    yeq     s0, a3, s1
    CHECK_EQ "cbo.flush keeps the capability", s0, 1
    CBO_OK  "cbo.flush before inval", F_FLUSH
    CBO_OK  "cbo.inval of a clean line", F_INVAL
    ly      a3, 0x90(s2)
    yeq     s0, a3, s1
    CHECK_EQ "cbo.inval of a clean line keeps the capability", s0, 1
    // An RVY build executes cbo.inval as cbo.flush, in M-mode too: memory
    // holds a capability, an integer store over it makes the cached line
    // dirty, and the inval writes the store back. An invalidate would drop
    // the store and re-expose the capability.
    sy      s1, 0xc0(s2)
    yaddi   a6, s2, 0xc0
    CBO_OK  "cbo.flush of the capability", F_FLUSH
    li      t3, 0x5a5aa5a5c3c33c3c
    sd      t3, 0xc8(s2)
    CBO_OK  "cbo.inval of a dirty line", F_INVAL
    ld      a4, 0xc8(s2)
    CHECK_RR "cbo.inval writes the dirty data back", a4, t3
    CHECK_TAG "cbo.inval does not re-expose the capability", 0, s2, 0xc0

    // Authority. The tag, seal and integrity of cs1.
    yhir    t2, s2
    yhiw    a6, s2, t2
    yaddi   a6, a6, 0x48
    CBO_FAULT "untagged: clean", F_CLEAN
    CBO_FAULT "untagged: flush", F_FLUSH
    CBO_FAULT "untagged: inval", F_INVAL
    CBO_FAULT "untagged: zero", F_ZERO
    yaddi   a6, s2, 0x48
    yseale  a6, a6
    CBO_FAULT "sealed: clean", F_CLEAN
    CBO_FAULT "sealed: zero", F_ZERO
    // Permissions: R and W for clean, flush and inval; W for zero.
    li      t2, PERM_R
    ypermc  a6, s2, t2
    yaddi   a6, a6, 0xc8
    CBO_FAULT "no R: clean", F_CLEAN
    CBO_FAULT "no R: flush", F_FLUSH
    CBO_FAULT "no R: inval", F_INVAL
    CBO_OK  "no R: zero", F_ZERO
    li      t2, PERM_W
    ypermc  a6, s2, t2
    yaddi   a6, a6, 0xc8
    CBO_FAULT "no W: clean", F_CLEAN
    CBO_FAULT "no W: flush", F_FLUSH
    CBO_FAULT "no W: inval", F_INVAL
    CBO_FAULT "no W: zero", F_ZERO
    // Bounds: 16 bytes inside the block [0x40, 0x80).
    MKCAP   a6, DDR_SCRATCH2 + 0x50, 0x10
    CBO_OK  "part of the block: clean", F_CLEAN
    CBO_OK  "part of the block: flush", F_FLUSH
    CBO_FAULT "part of the block: inval", F_INVAL
    CBO_FAULT "part of the block: zero", F_ZERO
    // One byte, the block's last.
    MKCAP   a6, DDR_SCRATCH2 + 0x7f, 1
    CBO_OK  "last byte of the block: clean", F_CLEAN
    CBO_FAULT "last byte of the block: inval", F_INVAL
    // Bounds starting right after the block, cs1 one below them.
    MKCAP   a6, DDR_SCRATCH2 + 0x80, 0x10
    li      t2, DDR_SCRATCH2 + 0x7f
    yaddrw  a6, a6, t2
    CBO_FAULT "bounds after the block: clean", F_CLEAN
    CBO_FAULT "bounds after the block: flush", F_FLUSH
    // Bounds ending right at the block, cs1 at their top.
    MKCAP   a6, DDR_SCRATCH2 + 0x30, 0x10
    yaddi   a6, a6, 0x10
    CBO_FAULT "bounds before the block: clean", F_CLEAN
    // Empty bounds inside the block.
    MKCAP   a6, DDR_SCRATCH2 + 0x60, 0
    CBO_FAULT "empty bounds: flush", F_FLUSH
    // The whole block, exactly.
    MKCAP   a6, DDR_SCRATCH2 + 0x40, 0x40
    yaddi   a6, a6, 0x3f
    CBO_OK  "exact block: inval", F_INVAL
    CBO_OK  "exact block: zero", F_ZERO

    // Base x0 is reserved for the four; prefetch with base x0 is a
    // hint and does nothing.
    TRAP_ARM 1f
    CBO     F_CLEAN, 0
1:  CHECK_TRAP "cbo.clean (x0)", CAUSE_ILLEGAL
    CHECK_TVAL "cbo.clean (x0)", CBO_BITS(F_CLEAN, 0)
    TRAP_ARM 1f
    CBO     F_FLUSH, 0
1:  CHECK_TRAP "cbo.flush (x0)", CAUSE_ILLEGAL
    CHECK_TVAL "cbo.flush (x0)", CBO_BITS(F_FLUSH, 0)
    TRAP_ARM 1f
    CBO     F_INVAL, 0
1:  CHECK_TRAP "cbo.inval (x0)", CAUSE_ILLEGAL
    CHECK_TVAL "cbo.inval (x0)", CBO_BITS(F_INVAL, 0)
    TRAP_ARM 1f
    CBO     F_ZERO, 0
1:  CHECK_TRAP "cbo.zero (x0)", CAUSE_ILLEGAL
    CHECK_TVAL "cbo.zero (x0)", CBO_BITS(F_ZERO, 0)
    TRAP_ARM 1f
    INSN32(0x00106013)                      // prefetch.r 0(x0)
    INSN32(0x00306013)                      // prefetch.w 0(x0)
    INSN32(0x00006013)                      // prefetch.i 0(x0)
1:  CHECK_NO_TRAP "prefetch with base x0"

    // ASR: cbo.inval needs it in PCC; the others do not.
    yaddi   a6, s2, 0xc0
    LADDR   s4, with_asr_again
    LADDR   t6, no_asr
    li      t2, PERM_ASR
    ypermc  t6, t6, t2
    jr      t6
no_asr:
    auipc   a3, 0
    ypermr  s0, a3
    CHECK_EQ "PCC has no ASR", s0, PERM_ROOT & ~PERM_ASR
    li      s8, -1
    li      s9, -1
    auipc   s7, 0
    yaddi   s7, s7, 12
    CBO     F_INVAL, A6
    CHECK_TRAP "no ASR: inval", CAUSE_ILLEGAL
    CHECK_TVAL "no ASR: inval", CBO_BITS(F_INVAL, A6)
    li      s8, -1
    auipc   s7, 0
    yaddi   s7, s7, 12
    CBO     F_FLUSH, A6
    CHECK_NO_TRAP "no ASR: flush"
    li      s8, -1
    auipc   s7, 0
    yaddi   s7, s7, 12
    CBO     F_CLEAN, A6
    CHECK_NO_TRAP "no ASR: clean"
    li      s8, -1
    auipc   s7, 0
    yaddi   s7, s7, 12
    CBO     F_ZERO, A6
    CHECK_NO_TRAP "no ASR: zero"
    // The ASR fault comes before the capability check.
    yhir    t2, a6
    yhiw    a6, a6, t2
    li      s8, -1
    li      s9, -1
    auipc   s7, 0
    yaddi   s7, s7, 12
    CBO     F_INVAL, A6
    CHECK_TRAP "no ASR, untagged cs1: inval", CAUSE_ILLEGAL
    jr      s4
with_asr_again:
    auipc   a3, 0
    ypermr  s0, a3
    CHECK_EQ "PCC has ASR again", s0, PERM_ROOT

    // S-mode with menvcfg.CBIE = 01: cbo.inval executes as a flush, with the
    // authority rule of cbo.inval.
    li      t0, ENVCFG_CBIE_FLUSH | ENVCFG_CBCFE | ENVCFG_CBZE
    csrs    CSR_MENVCFG, t0
    MKCAP   s3, DDR_SCRATCH2 + 0x7f, 1     // one byte of the block [0x40, 0x80)
    LADDR   s4, s_done
    ENTER_LOWER MSTATUS_MPP_S, s_part
s_part:
    ymv     a6, s3
    CBO_OK  "S: one byte, flush", F_FLUSH
    CBO_OK  "S: one byte, clean", F_CLEAN
    CBO_FAULT "S: one byte, inval as flush", F_INVAL
    yaddi   a6, s2, 0x88
    CBO_OK  "S: whole block, inval as flush", F_INVAL
    sy      s1, 0xa0(s2)
    CBO_OK  "S: inval as flush", F_INVAL
    ly      a3, 0xa0(s2)
    yeq     s0, a3, s1
    CHECK_EQ "S: inval as flush keeps the capability", s0, 1
    ymv     s7, s4
    li      s8, -1
    ecall
s_done:
    CHECK_EQ "back from S", s8, CAUSE_ECALL_S
    li      t0, ENVCFG_CBIE_FLUSH | ENVCFG_CBCFE | ENVCFG_CBZE
    csrc    CSR_MENVCFG, t0

    // CBIE is WARL: with cbo.inval always a flush, a write of 11 (invalidate)
    // stores 01 (flush), in menvcfg and in senvcfg.
    li      t0, ENVCFG_CBIE_MASK
    csrs    CSR_MENVCFG, t0
    csrr    a4, CSR_MENVCFG
    and     a4, a4, t0
    CHECK_EQ "menvcfg.CBIE: a write of 11 reads back 01", a4, ENVCFG_CBIE_FLUSH
    li      t0, ENVCFG_CBIE_MASK
    csrc    CSR_MENVCFG, t0
    csrs    CSR_SENVCFG, t0
    csrr    a4, CSR_SENVCFG
    and     a4, a4, t0
    CHECK_EQ "senvcfg.CBIE: a write of 11 reads back 01", a4, ENVCFG_CBIE_FLUSH
    li      t0, ENVCFG_CBIE_MASK
    csrc    CSR_SENVCFG, t0
    CHECK_EQ "traps taken", s11, 28
    TEST_END

    .bss
    .balign 64
ram_blocks: .zero 0xc0
