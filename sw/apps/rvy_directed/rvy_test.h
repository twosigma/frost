/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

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

// Harness for the RVY directed programs: start-up, a trap handler that
// records and recovers, per-check console lines and the pass/fail marker.
//
// One program is one assembly source that includes this file, opens with
// TEST_BEGIN and closes with TEST_END. The build profile is one of
//
//   RVY_PROFILE_RVY0     no RVY (plain RV64)
//   RVY_PROFILE_PURECAP  RVY, capability pointer mode only
//   RVY_PROFILE_HYBRID   RVY with Zyhybrid; the program starts in integer
//                        pointer mode, as the hart does at reset
// RVY_HYBRID_ENTRY with RVY_PROFILE_PURECAP runs a purecap program on the
// hybrid build: the harness enters capability pointer mode first.
//
// Console: one line per check, "  PASS: <name>" or
// "  FAIL: <name> got=<hex> exp=<hex>", then "<<PASS>>" or "<<FAIL>>".
//
// Register convention (a program must keep to it):
//   gp   purecap: the root capability at address 0, made from the reset PCC;
//        hybrid: the reset value of ddc
//   sp   stack
//   s4   at entry, the reset value of mtvec (free afterwards)
//   s5   scratch of the trap handler
//   s6   number of failed checks
//   s7   where the trap handler resumes (TRAP_ARM)
//   s8   mcause of the last trap, or -1 since the last TRAP_ARM
//   s9   mtval of the last trap
//   s10  mepc of the last trap (the whole capability in capability mode)
//   s11  number of traps taken
// The check macros clobber a0, a1, a2, t0, t1 and ra. In the hybrid profile
// they must be used in integer pointer mode with a ddc that reaches the
// console and the program's read-only data.

#ifndef RVY_TEST_H
#define RVY_TEST_H

#if !defined(RVY_PROFILE_RVY0) && !defined(RVY_PROFILE_PURECAP) && !defined(RVY_PROFILE_HYBRID)
#error "define one of RVY_PROFILE_RVY0, RVY_PROFILE_PURECAP, RVY_PROFILE_HYBRID"
#endif

// No instruction is compressed unless a program gives a 16-bit encoding.
.option norvc

// Memory the programs use. Low RAM and cached DDR are both ordinary memory;
// capability atomics are placed in DDR (they fault elsewhere on FROST).
#define UART_BASE 0x40000000
#define UART_TX_STATUS 0x28
#define DDR_SCRATCH 0x80100000
#define DDR_SCRATCH2 0x80200000
// The page tables of the translation programs: the root at DDR_PT and a
// second level at DDR_PT + 0x1000. FROST's page-table walker reads PTEs
// from cached DDR only, so they are not in low RAM.
#define DDR_PT 0x80300000

// CSR numbers (the assembler does not know every RVY name).
#define CSR_DDC 0x03f
#define CSR_UTIDC 0x07f
#define CSR_SSTATUS 0x100
#define CSR_STVEC 0x105
#define CSR_SENVCFG 0x10a
#define CSR_SSTATEEN0 0x10c
#define CSR_SSCRATCH 0x140
#define CSR_SEPC 0x141
#define CSR_SCAUSE 0x142
#define CSR_STVAL 0x143
#define CSR_STIDC 0x17f
#define CSR_SATP 0x180
#define CSR_MSTATUS 0x300
#define CSR_MISA 0x301
#define CSR_MEDELEG 0x302
#define CSR_MIDELEG 0x303
#define CSR_MTVEC 0x305
#define CSR_MENVCFG 0x30a
#define CSR_MSTATEEN0 0x30c
#define CSR_MSCRATCH 0x340
#define CSR_MEPC 0x341
#define CSR_MCAUSE 0x342
#define CSR_MTVAL 0x343
#define CSR_MTIDC 0x37f

#define ENVCFG_Y (1 << 9)
#define STATEEN_TIDC (1 << 3)
#define STATEEN_ENVCFG (1 << 62)
#define MSTATUS_MPP_M (3 << 11)
#define MSTATUS_MPP_S (1 << 11)

// Exception causes.
#define CAUSE_ILLEGAL 2
#define CAUSE_LOAD_ACCESS 5
#define CAUSE_STORE_ACCESS 7
#define CAUSE_ECALL_U 8
#define CAUSE_ECALL_S 9
#define CAUSE_ECALL_M 11
#define CAUSE_CHERI_FETCH 32
#define CAUSE_CHERI_LOAD 33
#define CAUSE_CHERI_STORE 34
#define CAUSE_CHERI_PTE_LOAD 35
#define CAUSE_CHERI_PTE_STORE 36

// Capability permission bits as YPERMR reports them and YPERMC takes them
// (RV64Y with Zylg). Bits 10 to 15 and 19 to 23 of a YPERMR result read one.
#define PERM_W (1 << 0)
#define PERM_LM (1 << 1)
#define PERM_LG (1 << 2)
#define PERM_SL (1 << 3)
#define PERM_G (1 << 4)
#define PERM_C (1 << 5)
#define PERM_SDP (15 << 6)
#define PERM_ASR (1 << 16)
#define PERM_X (1 << 17)
#define PERM_R (1 << 18)
#define PERM_ROOT 0xffffff
#define PERM_NONE 0xf8fc00

// Capability metadata (the upper 64 bits, as YHIR reports them).
#define META_ROOT_Y 0xf01fe80000000000 /* root, capability pointer mode */
#define META_ROOT_I 0xf01ff80000000000 /* root, integer pointer mode (Zyhybrid) */
#define META_P (1 << 44)
#define META_CT (1 << 27)

// LADDR reg, symbol: the address of a symbol of this program. In the purecap
// profile it is a capability derived from PCC.
#ifdef RVY_PROFILE_PURECAP
#define LADDR lly
#define PMV ymv
#define PADDI yaddi
#else
#define LADDR lla
#define PMV mv
#define PADDI addi
#endif

// LABS reg, symbol: the same for a symbol in RAM (below 2 GiB), from its
// absolute address; purecap: derived from the root in gp.
.macro LABS reg, symbol
    lui     \reg, %hi(\symbol)
    addi    \reg, \reg, %lo(\symbol)
#ifdef RVY_PROFILE_PURECAP
    yaddrw  \reg, gp, \reg
#endif
.endm

// CAPAT reg, value: the root capability in gp with the given address
// (purecap and hybrid).
.macro CAPAT reg, value
    li      \reg, \value
    yaddrw  \reg, gp, \reg
.endm

// PT_AT reg[, addr]: reg = the page table at addr (default DDR_PT), all
// 512 entries cleared (DDR is not loaded with the program, so a table is not
// assumed zero). Purecap: a capability from the root in gp. Clobbers t2
// and t3.
.macro PT_AT reg, addr=DDR_PT
#ifdef RVY_PROFILE_PURECAP
    CAPAT   \reg, \addr
#else
    li      \reg, \addr
#endif
    PMV     t2, \reg
    li      t3, 512
940: sd     zero, 0(t2)
    PADDI   t2, t2, 8
    addi    t3, t3, -1
    bnez    t3, 940b
.endm

// MKCAP reg, base, length: the root in gp narrowed to exact bounds.
// Clobbers t0.
.macro MKCAP reg, base, length
    CAPAT   \reg, \base
    li      t0, \length
    ybndsw  \reg, \reg, t0
.endm

// Hybrid: switch the pointer mode, and tell the assembler. Between CAP_ON and
// CAP_OFF the program is in capability pointer mode and must not use the
// check macros.
.macro CAP_ON
    ymodeswy
    .option capmode
.endm
.macro CAP_OFF
    ymodeswi
    .option nocapmode
.endm

// Hybrid: run one instruction with ddc = the capability in a register, then
// put the reset ddc (gp) back. A trap resumes at the restore. The check
// macros can be used afterwards (s8, s9, s10 hold the trap, if any).
.macro WITH_DDC ddcreg, insn:vararg
    TRAP_ARM 951f
    csrw    CSR_DDC, \ddcreg
950: \insn
951: csrw   CSR_DDC, gp
.endm

// An instruction given by its 32-bit or 16-bit encoding.
#define INSN32(x) .4byte x
#define INSN16(x) .2byte x

.macro TEST_BEGIN name
    .section .init, "ax"
    .globl  _start
_start:
#ifdef RVY_HYBRID_ENTRY
    // The hybrid build resets in integer pointer mode with Y disabled below
    // M: enter capability mode and enable Y for S and U.
    ymodeswy
    li      t0, ENVCFG_Y
    csrs    CSR_MENVCFG, t0
    csrs    CSR_SENVCFG, t0
#endif
#ifdef RVY_PROFILE_PURECAP
    auipc   gp, 0
    yaddrw  gp, gp, zero
#endif
#ifdef RVY_PROFILE_HYBRID
    csrr    gp, CSR_DDC
#endif
    LABS    sp, _stack_top
    LADDR   t0, rvy_trap_entry
    csrrw   s4, CSR_MTVEC, t0
    li      s6, 0
    li      s11, 0
    li      s8, -1
    LADDR   a0, 990f
    jal     ra, rvy_puts
    j       991f
    .pushsection .rodata
990: .asciz "\name\n"
    .popsection
991:
.endm

// Print a line of text.
.macro NOTE text
    LADDR   a0, 992f
    jal     ra, rvy_puts
    .pushsection .rodata
992: .asciz "\text\n"
    .popsection
.endm

// CHECK_EQ name, reg, value: reg must equal the constant.
.macro CHECK_EQ name, reg, value
    mv      a1, \reg
    li      a2, \value
    LADDR   a0, 993f
    jal     ra, rvy_check
    .pushsection .rodata
993: .asciz "\name"
    .popsection
.endm

// CHECK_RR name, reg, reg2: the two registers' integer values must be equal.
.macro CHECK_RR name, reg, reg2
    mv      a2, \reg2
    mv      a1, \reg
    LADDR   a0, 994f
    jal     ra, rvy_check
    .pushsection .rodata
994: .asciz "\name"
    .popsection
.endm

// TRAP_ARM label: the next trap resumes at label; forget the last cause.
.macro TRAP_ARM label
    LADDR   s7, \label
    li      s8, -1
    li      s9, -1
.endm

// Hybrid: the same, resuming in integer pointer mode with the root as PCC
// whatever the interrupted PCC was (needed when the trap is a fault on PCC
// itself).
.macro TRAP_ARM_FULL label
    TRAP_ARM \label
    yaddrw  s7, gp, s7
.endm

// After the resume label: the trap that was (or was not) taken.
.macro CHECK_TRAP name, cause
    CHECK_EQ "\name: cause", s8, \cause
.endm
.macro CHECK_NO_TRAP name
    CHECK_EQ "\name: no trap", s8, -1
.endm
.macro CHECK_TVAL name, value
    CHECK_EQ "\name: tval", s9, \value
.endm
.macro CHECK_TVAL_R name, reg
    CHECK_RR "\name: tval", s9, \reg
.endm

// Return to M-mode from S-mode or U-mode (see the trap handler).
.macro TO_MMODE
    TRAP_ARM 960f
    ecall
960:
.endm

// Enter S-mode or U-mode at label, from M-mode. Return to M-mode with
// TO_MMODE (an environment call the handler turns into a return in M-mode at
// the resume point given by TRAP_ARM).
.macro ENTER_LOWER mpp, label
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, \mpp
    csrs    CSR_MSTATUS, t0
    LADDR   t0, \label
    csrw    CSR_MEPC, t0
    mret
.endm

.macro TEST_END
    j       rvy_finish

    // The trap handler. It runs in the pointer mode mtvec carries: capability
    // mode in the purecap profile, integer pointer mode otherwise. The
    // instructions are the same in both; "csrw mepc, s7" writes the whole
    // capability in capability mode and the address alone in integer pointer
    // mode, which keeps the saved PCC metadata and so the interrupted pointer
    // mode. An environment call from S or U resumes in M-mode.
    .balign 4
rvy_trap_entry:
    csrr    s8, CSR_MCAUSE
    csrr    s9, CSR_MTVAL
    csrr    s10, CSR_MEPC
    addi    s11, s11, 1
    li      s5, CAUSE_ECALL_U
    beq     s8, s5, 995f
    li      s5, CAUSE_ECALL_S
    bne     s8, s5, 996f
995: li     s5, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, s5
996:
#ifdef RVY_PROFILE_HYBRID
    // A tagged s7 (TRAP_ARM_FULL) is written to mepc whole, which needs
    // capability mode; otherwise only the address is written.
    ytagr   s5, s7
    beqz    s5, 9961f
    ymodeswy
    csrw    CSR_MEPC, s7
    mret
9961:
#endif
    csrw    CSR_MEPC, s7
    mret

    // rvy_putc: a1 = character. Clobbers t0, t1.
rvy_putc:
    li      t0, UART_BASE
#ifdef RVY_PROFILE_PURECAP
    yaddrw  t0, gp, t0
#endif
997: lbu    t1, UART_TX_STATUS(t0)
    andi    t1, t1, 1
    beqz    t1, 997b
    sb      a1, 0(t0)
    ret

    // rvy_puts: a0 = string. Clobbers a0, a1, a2, t0, t1.
rvy_puts:
    PMV     a2, ra
998: lbu    a1, 0(a0)
    beqz    a1, 999f
    jal     ra, rvy_putc
    PADDI   a0, a0, 1
    j       998b
999: PMV    ra, a2
    ret

    // rvy_puthex: a0 = value, 16 hex digits. Clobbers a0, a1, a2, t0, t1.
rvy_puthex:
    PMV     a2, ra
    li      t1, 60
981: srl    a1, a0, t1
    andi    a1, a1, 15
    addi    a1, a1, -10
    bltz    a1, 982f
    addi    a1, a1, 39
982: addi   a1, a1, 58
    sd      t1, -8(sp)
    jal     ra, rvy_putc
    ld      t1, -8(sp)
    addi    t1, t1, -4
    bgez    t1, 981b
    PMV     ra, a2
    ret

    // rvy_check: a0 = name, a1 = got, a2 = expected.
rvy_check:
    sd      ra, -16(sp)
    sd      a0, -24(sp)
    sd      a1, -32(sp)
    sd      a2, -40(sp)
    beq     a1, a2, 983f
    addi    s6, s6, 1
    LADDR   a0, 986f
    j       984f
983: LADDR  a0, 985f
984: jal    ra, rvy_puts
    ld      a0, -24(sp)
#ifdef RVY_PROFILE_PURECAP
    // The name was passed as a capability; a doubleword reload has only its
    // address.
    yaddrw  a0, gp, a0
#endif
    jal     ra, rvy_puts
    ld      a1, -32(sp)
    ld      a2, -40(sp)
    beq     a1, a2, 987f
    LADDR   a0, 988f
    jal     ra, rvy_puts
    ld      a0, -32(sp)
    jal     ra, rvy_puthex
    LADDR   a0, 989f
    jal     ra, rvy_puts
    ld      a0, -40(sp)
    jal     ra, rvy_puthex
987: li     a1, 10
    jal     ra, rvy_putc
    ld      a0, -16(sp)
#ifdef RVY_PROFILE_PURECAP
    LADDR   ra, rvy_check
    yaddrw  ra, ra, a0
#else
    mv      ra, a0
#endif
    ret

rvy_finish:
    LADDR   a0, 971f
    bnez    s6, 970f
    LADDR   a0, 972f
970: jal    ra, rvy_puts
    // End of test for a simulator with a host interface; a plain RAM write
    // elsewhere.
    LABS    t0, tohost
    li      t1, 1
    sd      t1, 0(t0)
973: j      973b

    .pushsection .rodata
985: .asciz "  PASS: "
986: .asciz "  FAIL: "
988: .asciz " got="
989: .asciz " exp="
971: .asciz "<<FAIL>>\n"
972: .asciz "<<PASS>>\n"
    .popsection

    .section .tohost, "aw", @nobits
    .balign 16
    .globl  tohost
tohost: .zero 16
    .globl  fromhost
fromhost: .zero 16
.endm

#endif
