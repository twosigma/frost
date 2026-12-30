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

// Bare-metal hybrid stress program: frequent pointer-mode switches and
// ddc-authorised data accesses, mixed with traps and timer interrupts, in
// M, S and U. Self-checking, seeded, any number of iterations.
//
// Build profiles (Makefile): hybrid (the full program), hybridcap and purecap
// (the capability-mode subset: no ddc, no mode switch, no Y enable).
//
// Expected values follow riscv-cheri v0.9.10.1 (commit f24621e3, paths under
// src/cheri/); the Sail model is the check, not the source:
//   riscv-hybrid-integration.adoc:92-99   integer pointer mode: every data
//        access is authorised by ddc, address from rs1 alone; rs1 = x0
//        allowed
//   riscv-hybrid-integration.adoc:141-152 mode changes: YMODESWY/YMODESWI and
//        capability-mode JALR (which copies P with the target)
//   insns/modesw_32bit.adoc               no effect when already in that mode
//   riscv-hybrid-integration.adoc:219-226, :243-246  ddc is YLEN, U-mode
//        accessible, needs no ASR; widened CSRs are XLEN in integer pointer
//        mode
//   riscv-priv-integration.adoc:109       trap: pcc (with P) written to xepc
//   insns/mret_sret.adoc                  xRET: unseal xepc into pcc (with P)
//   riscv-priv-integration.adoc:280-312   33/34 for tag, seal, permission and
//        bounds before translation; xtval = address of the access
//   insns/load_exceptions.adoc, insns/store_exceptions.adoc  R / W required
//        (an AMO needs both, cause 34)
//   insns/load_32bit_cap.adoc             LY through an authority without C
//        clears the loaded tag
//   insns/store_32bit_cap.adoc            SY through an authority without C
//        stores tag 0
//   insns/acperm_32bit.adoc               YPERMC clears the permissions in rs2
//   riscv-priv-integration.adoc:942-998   effective enable (M always, S =
//        menvcfg.Y, U = menvcfg.Y & senvcfg.Y); with it 0 the RVY opcode and
//        the RVY CSRs are illegal, behaviour is integer whatever P is, ddc and
//        pcc still authorise
//   riscv-unpriv-integration.adoc:1306-1314 and FROST's choice: the
//        RV64Y-reserved Zca encodings are hints in integer pointer mode and
//        with the enable 0, illegal in capability mode
//   FROST's choice: an odd XLEN write to mepc/sepc in integer pointer mode, or
//        from a privilege whose enable is 0, clears bit 0 and keeps the tag;
//        a capability-mode write of an odd address clears the tag
//   Sstc (privileged ISA): stimecmp, menvcfg.STCE, mcounteren.TM
//
// Console: the name; on success "  seed= iterations= signature= traps=" and
// one "  info:" line (interrupt counts, instret, cycles: these depend on
// timing and are not part of the result), then <<PASS>>. On the first failed
// check: one "  FAIL:" line with the iteration, seed, op, check number, got,
// expected, extra information and the M trap registers, then <<FAIL>>.
// The signature is a hash of every checked value that does not depend on
// interrupt timing; for a given ELF it is the same on every correct hart.
//
// Pointer-mode oracle: the assembler macros below track the mode of every
// instruction and list the capability-mode stretches in .rodata.caprange.
// Every trap and interrupt handler checks that xepc is tagged and that its P
// bit is the mode of the code at that address (or, for a privilege whose Y
// enable is 0, the P it was entered with), so a wrong saved or restored mode
// is caught at the next trap even when the code would happen to run on.
//
// Platform: the harness's UART (transmit 0x4000_0000, status 0x4000_0028);
// ROM at 0 and RAM at 0x18000 (integer stack only); DDR at 0x8030_0000 to
// 0x8030_4510 for the data, the trap save areas and the parameters, all
// zero-tag at reset; the Sstc timer. The end is a write to tohost and a spin.
// On FROST the time CSR advances once per clock, so IRQ_* and STORM_* must be
// raised there (STORM_MIN above the handler's length after its re-arm,
// which includes up to two flushing mode switches). The seed and count are
// the two doublewords at stress_params (rodata), so one image can be patched
// for a long run.

#include "rvy_test.h"

#if defined(RVY_PROFILE_HYBRID)
#define HYB 1
#define HASP 1
#elif defined(RVY_PROFILE_PURECAP)
#define CAPONLY 1
#ifdef RVY_HYBRID_ENTRY
#define HASP 1
#endif
#else
#error "rvy_hybrid_stress builds for the hybrid, hybridcap or purecap profile"
#endif

#ifndef STRESS_SEED
#define STRESS_SEED 1
#endif
#ifndef STRESS_ITERS
#define STRESS_ITERS 20
#endif
// Timer delays in ticks of the time CSR (Sail: one tick per two
// instructions; FROST: one tick per clock).
#ifndef IRQ_MIN
#define IRQ_MIN 200
#endif
#ifndef IRQ_MASK
#define IRQ_MASK 511
#endif
#ifndef STORM_MIN
#define STORM_MIN 40
#endif
#ifndef STORM_MASK
#define STORM_MASK 63
#endif
#ifndef STRESS_BREAK
#define STRESS_BREAK 0
#endif

#define CSR_MIE        0x304
#define CSR_MCOUNTEREN 0x306
#define CSR_STIMECMP   0x14d
#define CSR_TIME       0xc01
#define CSR_MCYCLE     0xb00
#define CSR_MINSTRET   0xb02
#define MSTATUS_SIE    (1 << 1)
#define MSTATUS_MIE    (1 << 3)
#define MSTATUS_SPIE   (1 << 5)
#define MSTATUS_MPIE   (1 << 7)
#define MSTATUS_SPP    (1 << 8)
#define MIE_STIE       (1 << 5)
#define IRQ_STI        5
#define DELEG_EXC      ((1 << 2) | (1 << 33) | (1 << 34))

#define ARENA          0x80300000      /* two 4 KiB halves for the ddc op */
#define REGION_C       0x80302000      /* the mixed-mode and storm ops */
// The trap save areas and variables hold capabilities, so they are in DDR
// with the rest of the program's capability data (as in the directed suite);
// low RAM holds only the integer stack.
#define MCB_ADDR       0x80304000
#define SCB_ADDR       0x80304200
#define PB_ADDR        0x80304400
#define RDPRE          0x5eed5eed5eed5eed
#define PAT_K          0x9e3779b97f4a7c15
#define FNV_OFFSET     0xcbf29ce484222325
#define FNV_PRIME      0x100000001b3

// Kinds of the ddc op: 0 ld, 1 lw, 2 lbu, 3 sd, 4 sw, 5 sb, 6 amoadd.d,
// 7 amoswap.w, 8 ly, 9 sy. Bit masks by kind:
#define KIND_NEED_R    0x1c7   /* 0 1 2 6 7 8 */
#define KIND_NEED_W    0x2f8   /* 3 4 5 6 7 9 */
#define KIND_LOAD      0x107   /* 0 1 2 8: cause 33; else 34 */

// Per-trap save area (M: MCB_ADDR, S: SCB_ADDR) and the M variables (MCB only).
#define SV_T0 0
#define SV_T1 16
#define SV_T2 32
#define SV_A0 48
#define SV_A1 64
#define SV_A2 80
#define SV_A3 96
#define SV_T3 112
#define SV_RA 128
#define SV_DDC 144
#define VAR_EXP_P_S   160
#define VAR_EXP_P_U   168
#define VAR_EFFY_S    176
#define VAR_EFFY_U    184
#define VAR_IRQ_RNG   192
#define VAR_STORM     200
#define VAR_IRQS_M    208
#define VAR_IRQS_S    216
#define VAR_CTX_PRIV  224
#define VAR_CTX_ENTRY 232
#define VAR_SEED      240
#define VAR_ITERS     248
#define VAR_AB0       256
#define VAR_AB1       264
#define VAR_AB2       272
#define VAR_AB3       280
#define VAR_AB_CAUSE  288
#define VAR_AB_EPC    296
#define VAR_AB_TVAL   304
#define VAR_INSTRET0  312
#define VAR_CYCLE0    320
#define VAR_HBODY     328
#define VAR_SCRATCH   336
#define MCB_SIZE      384
#define SCB_SIZE      160

// Parameter block of the ddc op: two entries of 128 bytes.
#define E_B     0
#define E_L     8
#define E_PERM  16
#define E_VALID 24
#define E_KM    32
#define E_ADDR  40
#define E_VAL   48
#define E_CAUSE 56
#define E_TVAL  64
#define E_EPC   72
#define E_RD    80
#define E_WIN   96
#define PB_YOFF 256
#define PB_SIZE 272

// Failure numbers used outside the CHK counter.
#define ID_UNEXP      0xe001   /* unexpected trap in M: got = cause, exp = epc */
#define ID_SUNEXP     0xe002   /* unexpected trap in S */
#define ID_EPC_TAG    0xe003   /* xepc untagged at a trap */
#define ID_EPC_P      0xe004   /* xepc P differs from the mode of its address */
#define ID_V2_ADDR    0xe005   /* odd integer write of xepc: address */
#define ID_V2_TAG     0xe006   /* odd integer write of xepc: tag */
#define ID_IRQ        0xe007   /* an interrupt other than STI */

// --------------------------------------------------------------------------
// Pointer-mode bookkeeping. CUR_CAP is the mode of the next instruction as
// the assembler sees it. Every capability-mode stretch of code is recorded
// in .rodata.caprange as [start, end), which lets a trap handler check the P
// bit of xepc against the mode the code at that address runs in.
// --------------------------------------------------------------------------
#ifdef HYB
    .set CUR_CAP, 0
#else
    .set CUR_CAP, 1
#endif

.macro REGION_START
#ifdef HYB
.Lrs\@:
    .pushsection .rodata.caprange, "a"
    .8byte  .Lrs\@
    .popsection
    .option capmode
    .set CUR_CAP, 1
#endif
.endm
.macro REGION_END
#ifdef HYB
.Lre\@:
    .pushsection .rodata.caprange, "a"
    .8byte  .Lre\@
    .popsection
    .option nocapmode
    .set CUR_CAP, 0
#endif
.endm
// ymodeswy / ymodeswi from whichever mode the code is in.
.macro SWY
    ymodeswy
 .if CUR_CAP == 0
    REGION_START
 .endif
.endm
.macro SWI
    ymodeswi
 .if CUR_CAP
    REGION_END
 .endif
.endm

// An address of this program: a capability from PCC in capability mode.
.macro ADR reg, sym
 .if CUR_CAP
    lly     \reg, \sym
 .else
    lla     \reg, \sym
 .endif
.endm
// A RAM symbol: in capability mode derived from the root in gp (it is not
// in a PCC section).
.macro DSYM reg, sym
 .if CUR_CAP
    lui     \reg, %hi(\sym)
    addi    \reg, \reg, %lo(\sym)
    yaddrw  \reg, gp, \reg
 .else
    lla     \reg, \sym
 .endif
.endm
// One of the DDR blocks: an integer address, or in capability mode a
// capability from the root in gp.
.macro DBLK reg, addr
    li      \reg, \addr
 .if CUR_CAP
    yaddrw  \reg, gp, \reg
 .endif
.endm
// A data address in RAM or DDR for M code (capability from gp in caponly).
.macro DADDR reg, value
    li      \reg, \value
#ifdef CAPONLY
    yaddrw  \reg, gp, \reg
#endif
.endm
// Pointer arithmetic for M code.
.macro PTRADD rd, rs, rinc
#ifdef CAPONLY
    yadd    \rd, \rs, \rinc
#else
    add     \rd, \rs, \rinc
#endif
.endm
.macro PTRADDI rd, rs, imm
#ifdef CAPONLY
    yaddi   \rd, \rs, \imm
#else
    addi    \rd, \rs, \imm
#endif
.endm

// The PRNG (xorshift64 on s2). Clobbers t6.
.macro RNG reg
    slli    t6, s2, 13
    xor     s2, s2, t6
    srli    t6, s2, 7
    xor     s2, s2, t6
    slli    t6, s2, 17
    xor     s2, s2, t6
    mv      \reg, s2
.endm

// Fold a value into the signature.
.macro SIG reg
    xor     s3, s3, \reg
    mul     s3, s3, s6
.endm

// CHK got, exp: on a mismatch, report through ebreak (a0 = check number,
// a1 = got, a2 = expected). Usable in every privilege and mode. got must
// not be t6.
    .set CHKN, 0
.macro CHK got, exp
    .set CHKN, CHKN + 1
    beq     \got, \exp, .Lck\@
    mv      t6, \exp
    mv      a1, \got
    mv      a2, t6
    li      a0, CHKN
    ebreak
.Lck\@:
.endm
.macro CHKI got, imm
    li      t6, \imm
    CHK     \got, t6
.endm

// GUARD insn: the instruction may trap; the handler resumes after it with
// the trap in s8 (cause), s9 (tval), s10 (xepc). s8 = s9 = -1 if no trap.
.macro GUARD insn:vararg
    ADR     s7, .Lgr\@
    li      s8, -1
    li      s9, -1
    \insn
.Lgr\@: li  s7, 0
.endm
// The same, with a label on the instruction.
.macro GUARD_AT lbl, insn:vararg
    ADR     s7, .Lgr\@
    li      s8, -1
    li      s9, -1
\lbl:  \insn
.Lgr\@: li  s7, 0
.endm
// The same, recording the instruction's address in .rodata.acctab.
.macro GUARD_T insn:vararg
    ADR     s7, .Lgr\@
    li      s8, -1
    li      s9, -1
.Lgi\@: \insn
    .pushsection .rodata.acctab, "a"
    .8byte  .Lgi\@
    .popsection
.Lgr\@: li  s7, 0
.endm
#ifdef HYB
// A resume capability for a fault on PCC itself: root with P = 1.
.macro GUARD_FULL_AT lbl, insn:vararg
    lla     s7, .Lgr\@
    yaddrw  s7, gp, s7
    li      s8, -1
    li      s9, -1
\lbl:  \insn
.Lgr\@: li  s7, 0
.endm
#endif

// An op's entry. Hybrid: name_cap is a capability-mode entry that switches
// to integer pointer mode as its first instruction (right after the xRET).
.macro OP_ENTRY name
    .balign 4
#ifdef HYB
    REGION_START
\name\()_cap:
    SWI
#endif
\name:
.endm
// Return to the orchestrator. Hybrid: bit 8 of s4 chooses whether to switch
// to capability mode right before the ecall.
.macro OP_END
#ifdef HYB
    srli    t6, s4, 8
    andi    t6, t6, 1
    bnez    t6, .Loe\@
    ecall
.Loe\@:
    SWY
    ecall
    REGION_END
#else
    ecall
#endif
.endm

// Run the op at lint (or lcap for a capability-mode entry) in the context
// pick_ctx chose. t3 != 0: install ddc = t4 just before the mret (for a
// privilege whose Y enable is 0). The op returns by ecall; the handler
// resumes here through s5.
.macro RUN_CTX lint, lcap
    li      t0, MSTATUS_MIE
    csrc    CSR_MSTATUS, t0
    DBLK    t2, MCB_ADDR
    ld      t0, VAR_CTX_PRIV(t2)
    li      t1, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t1
    slli    t0, t0, 11
    csrs    CSR_MSTATUS, t0
    li      t1, MSTATUS_MPIE | MSTATUS_SIE | MSTATUS_SPIE
    csrs    CSR_MSTATUS, t1
#ifdef HYB
    ld      t0, VAR_CTX_ENTRY(t2)
    lla     t1, \lint
    bnez    t0, .La\@
    lla     t1, \lcap
.La\@:
    yaddrw  t1, gp, t1
    li      t2, 1
    beq     t0, t2, .Lb\@
    ymodew  t1, t1, zero
.Lb\@:
    lla     t0, .Lret\@
    yaddrw  s5, gp, t0
    SWY
    csrw    CSR_MEPC, t1
    beqz    t3, .Lc\@
    csrw    CSR_DDC, t4
.Lc\@:
    SWI
    mret
.Lret\@:
    csrw    CSR_DDC, gp
#else
    lly     t1, \lint
    csrw    CSR_MEPC, t1
    lly     s5, .Lret\@
    mret
.Lret\@:
#endif
.endm

// ==========================================================================
    .pushsection .rodata.caprange, "a"
    .balign 8
caprange_begin:
    .popsection
    .pushsection .rodata.acctab, "a"
    .balign 8
acctab:
#ifdef CAPONLY
    .rept 10
    .8byte 0
    .endr
#endif
    .popsection

    TEST_BEGIN "rvy_hybrid_stress"

    // ---------------------------------------------------------------- init
    ADR     t0, stress_params
    ld      s2, 0(t0)
    ld      s1, 8(t0)
    bnez    s2, 1f
    li      s2, 0x2545f4914f6cdd1d
1:  DBLK    t2, MCB_ADDR
    sd      s2, VAR_SEED(t2)
    sd      s1, VAR_ITERS(t2)
    li      t0, PAT_K
    xor     t0, t0, s2
    sd      t0, VAR_IRQ_RNG(t2)
    sd      zero, VAR_STORM(t2)
    sd      zero, VAR_IRQS_M(t2)
    sd      zero, VAR_IRQS_S(t2)
    sd      zero, VAR_HBODY(t2)
    li      t0, 1
    sd      t0, VAR_EFFY_S(t2)
    sd      t0, VAR_EFFY_U(t2)
    sd      t0, VAR_EXP_P_S(t2)
    sd      t0, VAR_EXP_P_U(t2)
    li      s3, FNV_OFFSET
    li      s6, FNV_PRIME
    li      tp, 0
    li      s7, 0
    li      s11, 0

    // Fill both halves of the arena with the pattern.
    DADDR   t0, ARENA
    li      t1, ARENA
    li      t2, ARENA + 0x2000
2:  li      t3, PAT_K
    mul     t3, t1, t3
    sd      t3, 0(t0)
    PTRADDI   t0, t0, 8
    addi    t1, t1, 8
    bltu    t1, t2, 2b

    // Scratch capabilities and trap vectors (capability-mode entries).
#ifdef HYB
    SWY
#endif
    DBLK    t0, MCB_ADDR
    csrw    CSR_MSCRATCH, t0
    DBLK    t0, SCB_ADDR
    csrw    CSR_SSCRATCH, t0
    lly     t0, m_trap_cap
    csrw    CSR_MTVEC, t0
    lly     t0, s_trap_cap
    csrw    CSR_STVEC, t0
#ifdef HYB
    SWI
#endif
    // Sstc: STCE, S may read time and write stimecmp.
    csrr    t0, CSR_MENVCFG
    li      t1, 1
    slli    t1, t1, 63
    or      t0, t0, t1
    csrw    CSR_MENVCFG, t0
    // Smstateen: the Y-enable op writes senvcfg from S.
    li      t0, STATEEN_ENVCFG
    csrs    CSR_MSTATEEN0, t0
    csrr    t0, CSR_MCOUNTEREN
    ori     t0, t0, 2
    csrw    CSR_MCOUNTEREN, t0
    csrw    CSR_MEDELEG, zero
    csrw    CSR_MIDELEG, zero
    csrr    t0, CSR_TIME
    li      t1, IRQ_MIN
    add     t0, t0, t1
    csrw    CSR_STIMECMP, t0
    li      t0, MIE_STIE
    csrw    CSR_MIE, t0
    DBLK    t2, MCB_ADDR
    csrr    t0, CSR_MINSTRET
    sd      t0, VAR_INSTRET0(t2)
    csrr    t0, CSR_MCYCLE
    sd      t0, VAR_CYCLE0(t2)
    li      t0, MSTATUS_MIE
    csrs    CSR_MSTATUS, t0

    // ----------------------------------------------------------- main loop
loop:
    beqz    s1, finish
    addi    s1, s1, -1
    addi    tp, tp, 1
    RNG     a0
    andi    s4, a0, 7
    srli    t1, a0, 32
    andi    t1, t1, 1
    slli    t1, t1, 8
    or      s4, s4, t1
    SIG     s4
    andi    t0, s4, 0xff
#ifdef HYB
    // 0, 7 ddc; 1 mix; 2 mode switches; 3 interrupt storm; 4 envcfg; 5, 6 xepc
    beqz    t0, do_op_ddc
    li      t1, 7
    beq     t0, t1, do_op_ddc
    li      t1, 1
    beq     t0, t1, do_op_mix
    li      t1, 2
    beq     t0, t1, do_op_sw
    li      t1, 3
    beq     t0, t1, do_op_storm
    li      t1, 4
    beq     t0, t1, do_op_env
    j       do_op_xepc
#else
    // 0-3 capability accesses; 4, 5 mixed stores; 6, 7 interrupt storm
    li      t1, 4
    bltu    t0, t1, do_op_ddc
    li      t1, 6
    bltu    t0, t1, do_op_mix
    j       do_op_storm
#endif

loop_tail:
    csrw    CSR_MEDELEG, zero
    csrw    CSR_MIDELEG, zero
    j       loop

    // -------------------------------------------------------------- finish
finish:
    li      t0, MSTATUS_MIE
    csrc    CSR_MSTATUS, t0
    li      t0, -1
    csrw    CSR_STIMECMP, t0
    csrr    s0, CSR_MINSTRET
    csrr    s1, CSR_MCYCLE
    DBLK    a5, MCB_ADDR
    ADR     a0, str_seed
    ld      a3, VAR_SEED(a5)
    jal     ra, pr_kv
    ADR     a0, str_iters
    mv      a3, tp
    jal     ra, pr_kv
    ADR     a0, str_sig
    mv      a3, s3
    jal     ra, pr_kv
    ADR     a0, str_traps
    mv      a3, s11
    jal     ra, pr_kv
    li      a1, 10
    jal     ra, rvy_putc
    ADR     a0, str_info
    jal     ra, rvy_puts
    DBLK    a5, MCB_ADDR
    ADR     a0, str_irqm
    ld      a3, VAR_IRQS_M(a5)
    jal     ra, pr_kv
    ADR     a0, str_irqs
    ld      a3, VAR_IRQS_S(a5)
    jal     ra, pr_kv
    ADR     a0, str_hbody
    ld      a3, VAR_HBODY(a5)
    jal     ra, pr_kv
    ADR     a0, str_instret
    ld      t0, VAR_INSTRET0(a5)
    sub     s0, s0, t0
    mv      a3, s0
    jal     ra, pr_kv
    ADR     a0, str_cycles
    ld      t0, VAR_CYCLE0(a5)
    sub     a3, s1, t0
    jal     ra, pr_kv
    ADR     a0, str_ipi
    li      a3, 0
    beqz    tp, 1f
    divu    a3, s0, tp
1:  jal     ra, pr_kv
    li      a1, 10
    jal     ra, rvy_putc
    li      s6, 0
    j       rvy_finish

    // pr_kv: print the string a0 then a3 in hex. Clobbers a0-a2, a4, t0, t1.
pr_kv:
    PMV     a4, ra
    jal     ra, rvy_puts
    mv      a0, a3
    jal     ra, rvy_puthex
    PMV     ra, a4
    ret

// ==========================================================================
// pick_ctx: choose and set up the context of the next op.
//   a0 = allowed privileges (bit 0 U, 1 S, 2 M) | CF_* flags
// Sets menvcfg.Y, senvcfg.Y, medeleg, mideleg, mtvec, stvec and the context
// variables. Returns a0 = 1 if the op's privilege has its Y enable 0.
// ==========================================================================
#define CF_NEEDY   (1 << 4)
#define CF_CAP     (1 << 5)
#define CF_NODELEG (1 << 6)
#define PRIV_ALL   7
pick_ctx:
    mv      t3, a0
    RNG     t4
    li      t0, 3
    remu    t0, t4, t0              // 0 U, 1 S, 2 M
1:  srl     t1, t3, t0
    andi    t1, t1, 1
    bnez    t1, 2f
    addi    t0, t0, 1
    li      t1, 3
    bltu    t0, t1, 1b
    li      t0, 0
    j       1b
2:  li      t1, 2
    bne     t0, t1, 3f
    li      t0, 3                   // priv code
3:  DBLK    t2, MCB_ADDR
    sd      t0, VAR_CTX_PRIV(t2)
#ifdef HYB
    srli    t1, t4, 8
    andi    t1, t1, 1               // menvcfg.Y
    srli    t5, t4, 9
    andi    t5, t5, 1               // senvcfg.Y
    andi    a0, t3, CF_NEEDY
    beqz    a0, 4f
    li      t1, 1
    li      t5, 1
4:  li      a0, ENVCFG_Y
    beqz    t1, 5f
    csrs    CSR_MENVCFG, a0
    j       6f
5:  csrc    CSR_MENVCFG, a0
6:  beqz    t5, 7f
    csrs    CSR_SENVCFG, a0
    j       8f
7:  csrc    CSR_SENVCFG, a0
8:  sd      t1, VAR_EFFY_S(t2)
    and     t5, t5, t1
    sd      t5, VAR_EFFY_U(t2)
    // effective enable of the chosen privilege -> a1
    li      a1, 1
    li      a0, 3
    beq     t0, a0, 9f
    mv      a1, t1
    li      a0, 1
    beq     t0, a0, 9f
    mv      a1, t5
9:
#else
    li      t1, 1
    li      a1, 1
#endif
    // delegation to S: not for M, only when S has its Y enable
    csrw    CSR_MEDELEG, zero
    csrw    CSR_MIDELEG, zero
    li      a0, 3
    beq     t0, a0, 10f
    beqz    t1, 10f
    andi    a0, t3, CF_NODELEG
    bnez    a0, 10f
    srli    a0, t4, 10
    andi    a0, a0, 1
    beqz    a0, 10f
    li      a0, DELEG_EXC
    csrw    CSR_MEDELEG, a0
    li      a0, MIE_STIE
    csrw    CSR_MIDELEG, a0
10:
#ifdef HYB
    // handler entry modes: integer (P = 1) or capability (P = 0)
    srli    a0, t4, 11
    andi    a0, a0, 1
    lla     t5, m_trap_int
    bnez    a0, 11f
    lla     t5, m_trap_cap
11: yaddrw  t5, gp, t5
    bnez    a0, 12f
    ymodew  t5, t5, zero
12: srli    a0, t4, 12
    andi    a0, a0, 1
    lla     t6, s_trap_int
    bnez    a0, 13f
    lla     t6, s_trap_cap
13: yaddrw  t6, gp, t6
    bnez    a0, 14f
    ymodew  t6, t6, zero
14: SWY
    csrw    CSR_MTVEC, t5
    csrw    CSR_STVEC, t6
    SWI
    // entry: 0 capability-mode label (P = 0), 1 integer label with P = 1,
    // 2 integer label with P = 0 (only where Y is disabled)
    srli    a0, t4, 13
    andi    a0, a0, 1
    beqz    a1, 16f
    li      t5, 1
    andi    t6, t3, CF_CAP
    beqz    t6, 17f
    beqz    a0, 17f
    li      t5, 0
    j       17f
16: li      t5, 1
    bnez    a0, 17f
    li      t5, 2
17: sd      t5, VAR_CTX_ENTRY(t2)
    li      a0, 1
    beq     t5, a0, 18f
    li      a0, 0
18: sd      a0, VAR_EXP_P_S(t2)
    sd      a0, VAR_EXP_P_U(t2)
    seqz    a0, a1
    // with Y disabled the op cannot switch to capability mode at its end
    beqz    a0, 19f
    andi    s4, s4, 0xff
19:
#else
    li      t5, 0
    sd      t5, VAR_CTX_ENTRY(t2)
    li      a0, 0
#endif
    ret

// ==========================================================================
// Op: ddc-authorised (capability-authorised in caponly) loads, stores and
// AMOs through random windows. M chooses two accesses; the executor runs
// them in the chosen context (hybrid: changing ddc between them, the second
// only when the privilege has Y), M checks against the spec.
// ==========================================================================
do_op_ddc:
    li      a0, PRIV_ALL | CF_CAP
    jal     ra, pick_ctx
    DBLK    s0, PB_ADDR
    sd      a0, PB_YOFF(s0)
    li      a1, 0
    mv      a2, a0
    jal     ra, gen_access
    DBLK    s0, PB_ADDR
    PTRADDI   s0, s0, 128
    li      a1, 1
    ld      a2, PB_YOFF-128(s0)
    jal     ra, gen_access
    DBLK    s0, PB_ADDR
    ly      a0, E_WIN(s0)
    ld      a1, E_ADDR(s0)
    ld      a2, E_KM(s0)
    ld      t0, PB_YOFF(s0)
    slli    t0, t0, 16
    or      a2, a2, t0
    ld      a3, E_VAL(s0)
    ly      a5, 128+E_WIN(s0)
    ld      a6, 128+E_ADDR(s0)
    ld      a7, 128+E_KM(s0)
    ld      t3, PB_YOFF(s0)
    ymv     t4, a0
    ld      s0, 128+E_VAL(s0)
    RUN_CTX op_ddc, op_ddc_cap
    DBLK    t0, PB_ADDR
    sd      a1, E_CAUSE(t0)
    sd      a3, E_TVAL(t0)
    sd      a0, E_EPC(t0)
    sd      a4, E_RD(t0)
    sd      s8, 128+E_CAUSE(t0)
    sd      s9, 128+E_TVAL(t0)
    sd      s10, 128+E_EPC(t0)
    sd      t5, 128+E_RD(t0)
    DBLK    s0, PB_ADDR
    jal     ra, ddc_verify
    DBLK    s0, PB_ADDR
    ld      t0, PB_YOFF(s0)
    bnez    t0, 1f
    PTRADDI   s0, s0, 128
    jal     ra, ddc_verify
1:  j       loop_tail

// gen_access: s0 = entry, a1 = arena half, a2 = 1 if the privilege has Y
// disabled (no LY/SY, integer pointer mode only). Clobbers a0, t0-t6.
gen_access:
    // Byte-granular base and length (exact at these sizes: checked below),
    // so that aligned accesses can straddle either bound.
    RNG     a0
    li      t0, 3200
    remu    t1, a0, t0
    li      t0, ARENA + 64
    add     t1, t1, t0
    slli    t2, a1, 12
    add     t1, t1, t2              // B
    srli    t2, a0, 40
    andi    t2, t2, 511
    addi    t2, t2, 1               // L
    sd      t1, E_B(s0)
    sd      t2, E_L(s0)
    yaddrw  t3, gp, t1
    ybndsw  t3, t3, t2
    ybaser  t4, t3
    CHK     t4, t1
    ylenr   t4, t3
    CHK     t4, t2
    li      t4, 0
    srli    t5, a0, 16
    andi    t5, t5, 3
    bnez    t5, 1f
    li      t5, PERM_R
    or      t4, t4, t5
1:  srli    t5, a0, 18
    andi    t5, t5, 3
    bnez    t5, 2f
    ori     t4, t4, PERM_W
2:  srli    t5, a0, 20
    andi    t5, t5, 1
    beqz    t5, 3f
    ori     t4, t4, PERM_C
3:  ypermc  t3, t3, t4
    srli    t5, a0, 24
    andi    t5, t5, 15
    bnez    t5, 4f
    yhir    t4, t3                  // untagged copy
    yhiw    t3, t3, t4
    j       5f
4:  li      t4, 1
    bne     t5, t4, 5f
    yseale  t3, t3                  // sealed
5:  ypermr  t4, t3
    sd      t4, E_PERM(s0)
    ytagr   t4, t3
    ytyper  t5, t3
    seqz    t5, t5
    and     t4, t4, t5
    sd      t4, E_VALID(s0)
    sy      t3, E_WIN(s0)
    RNG     a0
    li      t0, 10
    beqz    a2, 6f
    li      t0, 8
6:  remu    t3, a0, t0              // kind
#ifdef HYB
    li      t4, 0
    bnez    a2, 7f
    srli    t4, a0, 8
    andi    t4, t4, 1               // 1: the access runs in capability mode
7:
#else
    li      t4, 1
#endif
    slli    t5, t4, 8
    or      t5, t5, t3
    sd      t5, E_KM(s0)
    ADR     t5, sztab
    PTRADD    t5, t5, t3
    lbu     t6, 0(t5)               // size
    // address, naturally aligned. Half the time next to a bound: the
    // aligned slot holding B or B + L, or the slot before or the two after.
    srli    t0, a0, 60
    andi    t0, t0, 1
    beqz    t0, 8f
    mv      t5, t1
    srli    t0, a0, 61
    andi    t0, t0, 1
    beqz    t0, 9f
    add     t5, t1, t2
9:  neg     t0, t6
    and     t5, t5, t0
    srli    t0, a0, 62
    addi    t0, t0, -1
    mul     t0, t0, t6
    add     t5, t5, t0
    sd      t5, E_ADDR(s0)
    j       10f
8:  // uniform from 32 bytes below B to 32 above B + L
    addi    t0, t2, 64
    divu    t0, t0, t6
    srli    t5, a0, 16
    remu    t5, t5, t0
    mul     t5, t5, t6
    addi    t0, t1, -32
    andi    t0, t0, -16
    add     t5, t5, t0
    sd      t5, E_ADDR(s0)
10: RNG     a0
    sd      a0, E_VAL(s0)
    ret

// PAT dst, src: the arena pattern of the doubleword at src. Clobbers t6.
.macro PAT dst, src
    li      t6, PAT_K
    mul     \dst, \src, t6
.endm

// ddc_verify: s0 = entry. Checks one access against the spec, restores the
// memory it touched and folds the results into the signature.
ddc_verify:
    ld      t0, E_KM(s0)
    andi    t1, t0, 0xff            // kind
    srli    t2, t0, 8               // mode
    ld      a0, E_B(s0)
    ld      a1, E_L(s0)
    ld      a2, E_ADDR(s0)
    ld      a3, E_PERM(s0)
    ld      a5, E_VALID(s0)
    ADR     t3, sztab
    PTRADD    t3, t3, t1
    lbu     t3, 0(t3)               // size
    li      t4, KIND_NEED_R
    srl     t4, t4, t1
    andi    t4, t4, 1
    beqz    t4, 1f
    li      t5, PERM_R
    and     t5, a3, t5
    snez    t5, t5
    and     a5, a5, t5
1:  li      t4, KIND_NEED_W
    srl     t4, t4, t1
    andi    t4, t4, 1
    beqz    t4, 2f
    andi    t5, a3, PERM_W
    snez    t5, t5
    and     a5, a5, t5
2:  bgeu    a2, a0, 3f
    li      a5, 0
3:  add     t4, a2, t3
    add     t5, a0, a1
    bleu    t4, t5, 4f
    li      a5, 0
4:  li      a6, -1                  // expected cause
    bnez    a5, 5f
    li      t4, KIND_LOAD
    srl     t4, t4, t1
    andi    t4, t4, 1
    li      a6, CAUSE_CHERI_STORE
    beqz    t4, 5f
    li      a6, CAUSE_CHERI_LOAD
5:
#if STRESS_BREAK
    // Deliberately wrong expectation (BREAK=1): the load and store causes
    // swapped.
    li      t4, CAUSE_CHERI_LOAD + CAUSE_CHERI_STORE
    bltz    a6, 6f
    sub     a6, t4, a6
6:
#endif
    ld      t4, E_CAUSE(s0)
    CHK     t4, a6
    SIG     t4
    // memory: the granule's two doublewords as expected after the access
    andi    a0, a2, -16             // granule
    PAT     a1, a0                  // e0
    addi    t4, a0, 8
    PAT     a4, t4                  // e1
    li      a7, 0                   // expected tag
    bnez    a5, 7f
    // a fault: xtval, xepc, rd unchanged
    ld      t4, E_TVAL(s0)
    CHK     t4, a2
    SIG     t4
    ld      t4, E_EPC(s0)
    li      t5, 10
    mul     t5, t2, t5
    add     t5, t5, t1
    slli    t5, t5, 3
    ADR     t6, acctab
    PTRADD    t6, t6, t5
    ld      t5, 0(t6)
    CHK     t4, t5
    ld      t4, E_RD(s0)
    li      t5, RDPRE
    CHK     t4, t5
    j       20f
7:  // performed: the loaded value and the new memory contents
    srli    t2, a2, 3
    andi    t2, t2, 1               // which doubleword
    mv      t3, a1
    beqz    t2, 8f
    mv      t3, a4                  // old doubleword
8:  andi    t4, a2, 7
    slli    t4, t4, 3               // shift
    ld      t5, E_VAL(s0)
    li      a6, RDPRE               // expected rd
    li      t0, 0
    beq     t1, t0, k_ld
    li      t0, 1
    beq     t1, t0, k_lw
    li      t0, 2
    beq     t1, t0, k_lbu
    li      t0, 3
    beq     t1, t0, k_sd
    li      t0, 4
    beq     t1, t0, k_sw
    li      t0, 5
    beq     t1, t0, k_sb
    li      t0, 6
    beq     t1, t0, k_amoadd
    li      t0, 7
    beq     t1, t0, k_amoswap
    li      t0, 8
    beq     t1, t0, k_ly
    j       k_sy
k_ld:   mv      a6, t3
        j       19f
k_lw:   srl     a6, t3, t4
        sext.w  a6, a6
        j       19f
k_lbu:  srl     a6, t3, t4
        andi    a6, a6, 0xff
        j       19f
k_sd:   mv      t3, t5
        j       18f
k_sw:   li      t0, 0xffffffff
        sll     t0, t0, t4
        not     t0, t0
        and     t3, t3, t0
        slli    t5, t5, 32
        srli    t5, t5, 32
        sll     t5, t5, t4
        or      t3, t3, t5
        j       18f
k_sb:   li      t0, 0xff
        sll     t0, t0, t4
        not     t0, t0
        and     t3, t3, t0
        andi    t5, t5, 0xff
        sll     t5, t5, t4
        or      t3, t3, t5
        j       18f
k_amoadd:
        mv      a6, t3
        add     t3, t3, t5
        j       18f
k_amoswap:
        srl     a6, t3, t4
        sext.w  a6, a6
        j       k_sw
k_ly:   add     a6, a1, a4
        j       19f
k_sy:   mv      a1, t5
        yhir    a4, gp
        li      t0, PERM_C
        and     a7, a3, t0
        snez    a7, a7
        j       19f
18:     beqz    t2, 181f
        mv      a4, t3
        j       19f
181:    mv      a1, t3
19:     ld      t4, E_RD(s0)
        CHK     t4, a6
        SIG     t4
20: // compare the memory and its tag, then restore the pattern
    li      t0, ARENA
    sub     t0, a0, t0
    DADDR   t1, ARENA
    PTRADD    t1, t1, t0
    ld      t4, 0(t1)
    CHK     t4, a1
    SIG     t4
    ld      t4, 8(t1)
    CHK     t4, a4
    SIG     t4
    ly      t4, 0(t1)
    ytagr   t4, t4
    CHK     t4, a7
    SIG     t4
    PAT     t4, a0
    sd      t4, 0(t1)
    addi    t5, a0, 8
    PAT     t4, t5
    sd      t4, 8(t1)
    ret

    .pushsection .rodata
sztab: .byte 8, 4, 1, 8, 4, 1, 8, 4, 16, 16
    .balign 8
stress_params:
    .8byte STRESS_SEED
    .8byte STRESS_ITERS
str_seed:    .asciz "  seed="
str_iters:   .asciz " iterations="
str_sig:     .asciz " signature="
str_traps:   .asciz " traps="
str_info:    .asciz "  info:"
str_irqm:    .asciz " irqs_m="
str_irqs:    .asciz " irqs_s="
str_hbody:   .asciz " int_handler_bodies="
str_instret: .asciz " instret="
str_cycles:  .asciz " cycles="
str_ipi:     .asciz " instret_per_iteration="
str_fail:    .asciz "  FAIL: iteration="
str_op:      .asciz " op="
str_chk:     .asciz " check="
str_got:     .asciz " got="
str_exp:     .asciz " exp="
str_xtra:    .asciz " info="
str_mcause:  .asciz " mcause="
str_mepc:    .asciz " mepc="
str_mtval:   .asciz " mtval="
    .popsection

// The executor of the ddc op. a0/a5 = windows, a1/a6 = addresses, a2/a7 =
// kind | mode << 8 (a2: | Y-disabled << 16), a3/s0 = store values.
// Results of the first access: a0 = xepc, a1 = cause, a3 = xtval, a4 = rd;
// of the second: s10, s8, s9, t5.
    OP_ENTRY op_ddc
#ifdef HYB
    srli    t2, a2, 16
    bnez    t2, 1f
    csrw    CSR_DDC, a0
    ymv     t0, a0
1:
#else
    ymv     t0, a0
#endif
    mv      t1, a1
    mv      t2, a2
    mv      t3, a3
    jal     ra, do_access
    mv      a1, s8
    mv      a3, s9
    mv      a0, s10
    mv      a4, t5
#ifdef HYB
    srli    t2, a2, 16
    bnez    t2, 2f
    csrw    CSR_DDC, a5
#endif
    ymv     t0, a5
    mv      t1, a6
    mv      t2, a7
    mv      t3, s0
    jal     ra, do_access
#ifdef HYB
    csrw    CSR_DDC, gp
2:
#endif
    OP_END

// do_access: t0 = window capability (capability mode), t1 = address,
// t2 = kind | mode << 8, t3 = store value. Result in t5 (RDPRE if nothing
// was loaded; LY: address + metadata, tag checked zero here).
do_access:
    li      t5, RDPRE
    andi    t6, t2, 0xff
#ifdef HYB
    srli    t4, t2, 8
    andi    t4, t4, 1
    bnez    t4, da_cap
    li      t4, 0
    beq     t6, t4, da_i0
    li      t4, 1
    beq     t6, t4, da_i1
    li      t4, 2
    beq     t6, t4, da_i2
    li      t4, 3
    beq     t6, t4, da_i3
    li      t4, 4
    beq     t6, t4, da_i4
    li      t4, 5
    beq     t6, t4, da_i5
    li      t4, 6
    beq     t6, t4, da_i6
    li      t4, 7
    beq     t6, t4, da_i7
    li      t4, 8
    beq     t6, t4, da_i8
    j       da_i9
da_i0: GUARD_T ld t5, 0(t1)
    ret
da_i1: GUARD_T lw t5, 0(t1)
    ret
da_i2: GUARD_T lbu t5, 0(t1)
    ret
da_i3: GUARD_T sd t3, 0(t1)
    ret
da_i4: GUARD_T sw t3, 0(t1)
    ret
da_i5: GUARD_T sb t3, 0(t1)
    ret
da_i6: GUARD_T amoadd.d t5, t3, (t1)
    ret
da_i7: GUARD_T amoswap.w t5, t3, (t1)
    ret
da_i8: GUARD_T ly t5, 0(t1)
    li      t4, -1
    bne     s8, t4, 1f
    ytagr   t4, t5
    CHKI    t4, 0
    yhir    t4, t5
    add     t5, t5, t4
1:  ret
da_i9: yaddrw t4, gp, t3
    GUARD_T sy t4, 0(t1)
    ret
da_cap:
    SWY
#endif
    yaddrw  t0, t0, t1
    li      t4, 0
    beq     t6, t4, da_c0
    li      t4, 1
    beq     t6, t4, da_c1
    li      t4, 2
    beq     t6, t4, da_c2
    li      t4, 3
    beq     t6, t4, da_c3
    li      t4, 4
    beq     t6, t4, da_c4
    li      t4, 5
    beq     t6, t4, da_c5
    li      t4, 6
    beq     t6, t4, da_c6
    li      t4, 7
    beq     t6, t4, da_c7
    li      t4, 8
    beq     t6, t4, da_c8
    j       da_c9
da_c0: GUARD_T ld t5, 0(t0)
    j       da_cap_out
da_c1: GUARD_T lw t5, 0(t0)
    j       da_cap_out
da_c2: GUARD_T lbu t5, 0(t0)
    j       da_cap_out
da_c3: GUARD_T sd t3, 0(t0)
    j       da_cap_out
da_c4: GUARD_T sw t3, 0(t0)
    j       da_cap_out
da_c5: GUARD_T sb t3, 0(t0)
    j       da_cap_out
da_c6: GUARD_T amoadd.d t5, t3, (t0)
    j       da_cap_out
da_c7: GUARD_T amoswap.w t5, t3, (t0)
    j       da_cap_out
da_c8: GUARD_T ly t5, 0(t0)
    li      t4, -1
    bne     s8, t4, da_cap_out
    ytagr   t4, t5
    CHKI    t4, 0
    yhir    t4, t5
    add     t5, t5, t4
    j       da_cap_out
da_c9: yaddrw t4, gp, t3
    GUARD_T sy t4, 0(t0)
da_cap_out:
#ifdef HYB
    SWI
#endif
    ret

// ==========================================================================
// Op: capability-mode and integer-pointer-mode code on the same data.
// Capability stores in integer pointer mode through ddc, integer stores and
// AMOs over capabilities, the C permission of ddc on SY and LY.
//   a0 = granule address, a1 = byte offset 0..15, a2 = value,
//   a3 = authority without C
// ==========================================================================
do_op_mix:
    li      a0, PRIV_ALL | CF_NEEDY | CF_CAP
    jal     ra, pick_ctx
    RNG     a0
    andi    t0, a0, 0x3f
    slli    t0, t0, 4
    li      t1, REGION_C
    add     t0, t0, t1
    srli    a1, a0, 8
    andi    a1, a1, 15
    RNG     a2
    mv      a0, t0
    li      t0, PERM_C
    ypermc  a3, gp, t0
    li      t3, 0
    RUN_CTX op_mix, op_mix_cap
    j       loop_tail

// MERGE8 dst, src, offreg: src with byte offreg replaced by 0xa5. Clobbers
// t6 and a5.
.macro MERGE8 dst, src, offreg
    slli    a5, \offreg, 3
    li      t6, 0xff
    sll     t6, t6, a5
    not     t6, t6
    and     \dst, \src, t6
    li      t6, 0xa5
    sll     t6, t6, a5
    or      \dst, \dst, t6
.endm

    OP_ENTRY op_mix
#ifdef HYB
    yaddrw  t0, gp, a2              // a tagged capability c
    sy      t0, 0(a0)               // integer pointer mode, through ddc
    SWY
    yaddrw  t1, gp, a0
    ly      t2, 0(t1)               // capability mode, through t1
    ytagr   t3, t2
    CHKI    t3, 1
    yeq     t3, t2, t0
    CHKI    t3, 1
    SWI
    add     t4, a0, a1
    li      t5, 0xa5
    sb      t5, 0(t4)               // integer byte store over c
    SWY
    ly      t2, 0(t1)
    ytagr   t3, t2
    CHKI    t3, 0
    ld      t3, 0(t1)
    ld      t4, 8(t1)
    SWI
    yhir    a6, t0                  // metadata of c
    li      t5, 8
    bgeu    a1, t5, 1f
    MERGE8  a7, a2, a1
    CHK     t3, a7
    CHK     t4, a6
    j       2f
1:  addi    t5, a1, -8
    MERGE8  a7, a6, t5
    CHK     t3, a2
    CHK     t4, a7
2:  SIG     t3
    SIG     t4
    // capability-mode SY, then an integer-pointer-mode AMO over it
    SWY
    sy      t0, 0(t1)
    SWI
    li      t5, 0x1234
    amoswap.d t6, t5, (a0)
    mv      t3, t6
    CHK     t3, a2
    ly      t2, 0(a0)
    ytagr   t3, t2
    CHKI    t3, 0
    mv      t3, t2
    CHKI    t3, 0x1234
    // integer-pointer-mode SY through a ddc without C: stored tag 0
    csrw    CSR_DDC, a3
    sy      t0, 0(a0)
    csrw    CSR_DDC, gp
    SWY
    ly      t2, 0(t1)
    SWI
    ytagr   t3, t2
    CHKI    t3, 0
    mv      t3, t2
    CHK     t3, a2
    // integer-pointer-mode LY through a ddc without C: loaded tag 0
    sy      t0, 0(a0)
    csrw    CSR_DDC, a3
    ly      t2, 0(a0)
    csrw    CSR_DDC, gp
    ytagr   t3, t2
    CHKI    t3, 0
    ly      t2, 0(a0)
    ytagr   t3, t2
    CHKI    t3, 1
    // capability-mode integer store over it, integer-pointer-mode LY
    SWY
    sd      a1, 8(t1)
    SWI
    ly      t2, 0(a0)
    ytagr   t3, t2
    CHKI    t3, 0
    yhir    t3, t2
    CHK     t3, a1
    SIG     t3
#else
    yaddrw  t0, gp, a2              // a tagged capability c
    yaddrw  t1, gp, a0              // the granule
    sy      t0, 0(t1)
    ly      t2, 0(t1)
    ytagr   t3, t2
    CHKI    t3, 1
    yeq     t3, t2, t0
    CHKI    t3, 1
    add     t5, a0, a1
    yaddrw  t4, t1, t5
    li      t5, 0xa5
    sb      t5, 0(t4)               // byte store over c
    ly      t2, 0(t1)
    ytagr   t3, t2
    CHKI    t3, 0
    ld      t3, 0(t1)
    ld      t4, 8(t1)
    yhir    a6, t0
    li      t5, 8
    bgeu    a1, t5, 1f
    MERGE8  a7, a2, a1
    CHK     t3, a7
    CHK     t4, a6
    j       2f
1:  addi    t5, a1, -8
    MERGE8  a7, a6, t5
    CHK     t3, a2
    CHK     t4, a7
2:  SIG     t3
    SIG     t4
    sy      t0, 0(t1)
    li      t5, 0x1234
    amoswap.d t6, t5, (t1)
    mv      t3, t6
    CHK     t3, a2
    ly      t2, 0(t1)
    ytagr   t3, t2
    CHKI    t3, 0
    mv      t3, t2
    CHKI    t3, 0x1234
    li      t5, PERM_C
    ypermc  t4, t1, t5              // the granule without C
    sy      t0, 0(t4)
    ly      t2, 0(t1)
    ytagr   t3, t2
    CHKI    t3, 0
    sy      t0, 0(t1)
    ly      t2, 0(t4)
    ytagr   t3, t2
    CHKI    t3, 0
    ly      t2, 0(t1)
    ytagr   t3, t2
    CHKI    t3, 1
    sd      a1, 8(t1)
    ly      t2, 0(t1)
    ytagr   t3, t2
    CHKI    t3, 0
    yhir    t3, t2
    CHK     t3, a1
    SIG     t3
#endif
    OP_END

// ==========================================================================
// Op: an interrupt storm over mode switches. The timer is re-armed with
// short delays while the op runs.  a0 = counter address, a1 = rounds.
// ==========================================================================
do_op_storm:
    li      a0, PRIV_ALL | CF_NEEDY | CF_CAP
    jal     ra, pick_ctx
    DBLK    t2, MCB_ADDR
    li      t0, 1
    sd      t0, VAR_STORM(t2)
    csrr    t0, CSR_TIME
    addi    t0, t0, STORM_MIN
    csrw    CSR_STIMECMP, t0
    li      a0, REGION_C + 0x800
    DADDR   t0, REGION_C + 0x800
    sd      zero, 0(t0)
    li      a1, 48
    li      t3, 0
    RUN_CTX op_storm, op_storm_cap
    DBLK    t2, MCB_ADDR
    sd      zero, VAR_STORM(t2)
    csrr    t0, CSR_TIME
    li      t1, IRQ_MIN
    add     t0, t0, t1
    csrw    CSR_STIMECMP, t0
    DADDR   t0, REGION_C + 0x800
    ld      t1, 0(t0)
    CHKI    t1, 48
    CHKI    a1, 0
    SIG     t1
    j       loop_tail

    OP_ENTRY op_storm
#ifdef HYB
    yaddrw  a2, gp, a0
1:  SWY
    auipc   t0, 0
    ly      t1, 16(a2)
    sy      t1, 32(a2)
    SWI
    auipc   t2, 0
    ytagr   t3, t0
    CHKI    t3, 1
    ytagr   t3, t2
    CHKI    t3, 0
    SWY
    SWI
    SWY
    ymodeswy
    SWI
    ymodeswi
    ld      t4, 0(a0)
    addi    t4, t4, 1
    sd      t4, 0(a0)
    addi    a1, a1, -1
    bnez    a1, 1b
#else
    yaddrw  a2, gp, a0
1:  auipc   t0, 0
    ytagr   t3, t0
    CHKI    t3, 1
    ly      t1, 16(a2)
    sy      t1, 32(a2)
    jal     ra, storm_leaf
    ld      t4, 0(a2)
    addi    t4, t4, 1
    sd      t4, 0(a2)
    addi    a1, a1, -1
    bnez    a1, 1b
#endif
    OP_END
#ifdef CAPONLY
storm_leaf:
    auipc   t2, 0
    ytagr   t3, t2
    CHKI    t3, 1
    ret
#endif

#ifdef HYB
// ==========================================================================
// Op: mode switches back to back, around deliberate traps, and by
// capability-mode JALR into integer code.
// ==========================================================================
do_op_sw:
    li      a0, PRIV_ALL | CF_NEEDY | CF_CAP
    jal     ra, pick_ctx
    li      t3, 0
    RUN_CTX op_sw, op_sw_cap
    j       loop_tail

    OP_ENTRY op_sw
    SWY
    ymodeswy
    auipc   t0, 0
    SWI
    ymodeswi
    auipc   t1, 0
    SWY
    SWI
    SWY
    auipc   t2, 0
    SWI
    ytagr   t3, t0
    CHKI    t3, 1
    ymoder  t3, t0
    CHKI    t3, 0
    ytagr   t3, t1
    CHKI    t3, 0
    ytagr   t3, t2
    CHKI    t3, 1
    // a trap in capability mode right after a switch
    SWY
    GUARD_AT sw_l1, .4byte 0
    SWI
    mv      t3, s8
    CHKI    t3, CAUSE_ILLEGAL
    mv      t3, s9
    CHKI    t3, 0
    ymoder  t3, s10
    CHKI    t3, 0
    lla     t4, sw_l1
    mv      t3, s10
    CHK     t3, t4
    SIG     s8
    // a trap in integer pointer mode right after two switches
    SWY
    SWI
    GUARD_AT sw_l2, .4byte 0
    mv      t3, s8
    CHKI    t3, CAUSE_ILLEGAL
    ymoder  t3, s10
    CHKI    t3, 1
    lla     t4, sw_l2
    mv      t3, s10
    CHK     t3, t4
    // rs1 = x0: reserved in capability mode, legal in integer pointer mode
    SWY
    GUARD_AT sw_l3, INSN32(0x00003e03)      // ld t3, 0(x0)
    SWI
    mv      t3, s8
    CHKI    t3, CAUSE_ILLEGAL
    mv      t3, s9
    CHKI    t3, 0x00003e03
    GUARD   ld t3, 0(zero)
    mv      t3, s8
    CHKI    t3, -1
    SIG     s9
    // capability-mode JALR into integer code and back
    SWY
    lly     t0, sw_int_tgt
    li      t1, 1
    ymodew  t0, t0, t1
    jalr    ra, 0(t0)
    auipc   t2, 0
    ytagr   t3, t2
    CHKI    t3, 1
    SWI
    OP_END
sw_int_tgt:
    auipc   t1, 0
    ytagr   t3, t1
    CHKI    t3, 0
    SWY
    jalr    x0, 0(ra)
    REGION_END

// ==========================================================================
// Op: Y enable flips. M sets menvcfg.Y and senvcfg.Y, or S sets senvcfg.Y
// itself before entering U. The target probes the RVY opcode, ddc, YMODESWI,
// the Zca hints and rs1 = x0.
//   a3 = a tagged capability, a6 = new senvcfg (S path), a7 = effective Y
// Results: a0/a1 ytagr cause/tval, a2 csrr ddc cause, a4/a5 ymodeswi cause/
// tval, t3 c.addi a3, 0 cause, t5 ld 0(x0) cause, a6/a7 capability-mode
// c.addi t1, 0 cause/tval.
// ==========================================================================
do_op_env:
    RNG     s0
    csrw    CSR_MEDELEG, zero
    csrw    CSR_MIDELEG, zero
    DBLK    t2, MCB_ADDR
    srli    t0, s0, 2
    andi    t0, t0, 1               // mY
    li      t1, ENVCFG_Y
    beqz    t0, 1f
    csrs    CSR_MENVCFG, t1
    j       2f
1:  csrc    CSR_MENVCFG, t1
2:  srli    t3, s0, 3
    andi    t3, t3, 1               // sY now
    beqz    t3, 3f
    csrs    CSR_SENVCFG, t1
    j       4f
3:  csrc    CSR_SENVCFG, t1
4:  sd      t0, VAR_EFFY_S(t2)
    srli    t4, s0, 5
    andi    t4, t4, 1               // P for S if Y is off there
    beqz    t0, 5f
    li      t4, 1
5:  sd      t4, VAR_EXP_P_S(t2)
    andi    t1, s0, 1
    beqz    t1, env_u
    // target S, entered directly
    mv      a7, t0
    li      t1, 1
    sd      t1, VAR_CTX_PRIV(t2)
    and     t5, t0, t3
    sd      t5, VAR_EFFY_U(t2)
    li      t5, 1
    beq     t4, t5, 6f
    li      t5, 2
6:  sd      t5, VAR_CTX_ENTRY(t2)
    DBLK    t1, PB_ADDR
    sd      a7, 0(t1)
    ymv     a3, gp
    li      t3, 0
    RUN_CTX op_env, op_env
    j       env_check
env_u:
    srli    t5, s0, 6
    andi    t5, t5, 1               // P for U if Y is off there
    srli    t1, s0, 1
    andi    t1, t1, 1
    bnez    t1, env_via_s
    // target U, entered directly
    and     a7, t0, t3
    sd      a7, VAR_EFFY_U(t2)
    beqz    a7, 7f
    li      t5, 1
7:  sd      t5, VAR_EXP_P_U(t2)
    sd      zero, VAR_CTX_PRIV(t2)
    li      t1, 1
    beq     t5, t1, 8f
    li      t1, 2
8:  sd      t1, VAR_CTX_ENTRY(t2)
    DBLK    t1, PB_ADDR
    sd      a7, 0(t1)
    ymv     a3, gp
    li      t3, 0
    RUN_CTX op_env, op_env
    j       env_check
env_via_s:
    // S writes senvcfg.Y = bit 4 of s0, then SRET to U
    srli    t1, s0, 4
    andi    t1, t1, 1
    and     a7, t0, t1
    sd      a7, VAR_EFFY_U(t2)
    beqz    a7, 9f
    li      t5, 1
9:  sd      t5, VAR_EXP_P_U(t2)
    csrr    a6, CSR_SENVCFG
    li      t3, ENVCFG_Y
    not     t3, t3
    and     a6, a6, t3
    slli    t1, t1, 9
    or      a6, a6, t1
    li      t1, 1
    sd      t1, VAR_CTX_PRIV(t2)
    li      t1, 1
    beq     t4, t1, 10f
    li      t1, 2
10: sd      t1, VAR_CTX_ENTRY(t2)
    // sepc = op_env with U's P; SPP = U
    lla     t1, op_env
    yaddrw  t1, gp, t1
    li      t3, 1
    beq     t5, t3, 11f
    ymodew  t1, t1, zero
11: SWY
    csrw    CSR_SEPC, t1
    SWI
    li      t1, MSTATUS_SPP
    csrc    CSR_MSTATUS, t1
    DBLK    t1, PB_ADDR
    sd      a7, 0(t1)
    ymv     a3, gp
    li      t3, 0
    RUN_CTX op_env_s, op_env_s
env_check:
    DBLK    t1, PB_ADDR
    ld      s0, 0(t1)               // effective Y of the target
    SIG     s0
    lla     t1, env_e1
    lwu     t1, 0(t1)
    lla     t2, env_e3
    lwu     t2, 0(t2)
    beqz    s0, 12f
    CHKI    a0, -1
    CHKI    a2, -1
    CHKI    a4, -1
    CHKI    a6, CAUSE_ILLEGAL
    CHKI    a7, 0x0301
    j       13f
12: CHKI    a0, CAUSE_ILLEGAL
    CHK     a1, t1
    CHKI    a2, CAUSE_ILLEGAL
    CHKI    a4, CAUSE_ILLEGAL
    CHK     a5, t2
    CHKI    a6, -1
13: CHKI    t3, -1
    CHKI    t5, -1
    ytagr   t4, a3
    CHKI    t4, 0
    SIG     a0
    SIG     a2
    SIG     a4
    SIG     a6
    j       loop_tail

    .balign 4
op_env_s:
    li      t0, MSTATUS_SIE
    csrc    CSR_SSTATUS, t0
    csrw    CSR_SENVCFG, a6
    li      t0, MSTATUS_SPIE
    csrs    CSR_SSTATUS, t0
    sret
    .balign 4
op_env:
    GUARD_AT env_e1, ytagr t0, gp
    mv      a0, s8
    mv      a1, s9
    GUARD   csrr t0, CSR_DDC
    mv      a2, s8
    GUARD_AT env_e3, ymodeswi
    mv      a4, s8
    mv      a5, s9
    GUARD   .2byte 0x0681, 0x0001   // c.addi a3, 0; c.nop
    mv      t3, s8
    GUARD   ld t4, 0(zero)
    mv      t5, s8
    li      a6, -1
    beqz    a7, 1f
    SWY
    GUARD   .2byte 0x0301, 0x0001   // c.addi t1, 0 (reserved); c.nop
    SWI
    mv      a6, s8
    mv      a7, s9
1:  ecall

// ==========================================================================
// Op: odd XLEN writes to mepc and sepc, and an odd
// capability-mode write to mepc that clears the tag.
// ==========================================================================
do_op_xepc:
    RNG     s0
    csrw    CSR_MEDELEG, zero
    csrw    CSR_MIDELEG, zero
    DBLK    t2, MCB_ADDR
    li      t0, 1
    sd      t0, VAR_CTX_ENTRY(t2)
    andi    t1, s0, 1
    bnez    t1, xepc_s
    li      t0, 3
    sd      t0, VAR_CTX_PRIV(t2)
    li      t3, 0
    RUN_CTX op_xepc_m, op_xepc_m
    j       loop_tail
xepc_s:
    srli    t0, s0, 1
    andi    t0, t0, 1               // menvcfg.Y
    li      t1, ENVCFG_Y
    beqz    t0, 1f
    csrs    CSR_MENVCFG, t1
    j       2f
1:  csrc    CSR_MENVCFG, t1
2:  sd      t0, VAR_EFFY_S(t2)
    srli    t4, s0, 2
    andi    t4, t4, 1
    beqz    t0, 3f
    li      t4, 1
3:  sd      t4, VAR_EXP_P_S(t2)
    li      t1, 1
    sd      t1, VAR_CTX_PRIV(t2)
    li      t1, 1
    beq     t4, t1, 4f
    li      t1, 2
4:  sd      t1, VAR_CTX_ENTRY(t2)
    // sepc preset: a root capability with S's P
    yaddrw  t1, gp, zero
    li      t3, 1
    beq     t4, t3, 5f
    ymodew  t1, t1, zero
5:  SWY
    csrw    CSR_SEPC, t1
    SWI
    li      t3, 0
    RUN_CTX op_xepc_s, op_xepc_s
    j       loop_tail

    .balign 4
op_xepc_m:
    li      t0, MSTATUS_MIE
    csrc    CSR_MSTATUS, t0
    lla     t1, xm_tgt
    ori     t2, t1, 1
    csrw    CSR_MEPC, t2            // odd integer-pointer-mode write
    csrr    t3, CSR_MEPC
    CHK     t3, t1
    SWY
    csrr    t4, CSR_MEPC
    SWI
    ytagr   t3, t4
    CHKI    t3, 1
    li      t0, MSTATUS_MPP_M | MSTATUS_MPIE
    csrs    CSR_MSTATUS, t0
    mret
xm_tgt:
    auipc   t4, 0
    ytagr   t3, t4
    CHKI    t3, 0
    li      t0, MSTATUS_MIE
    csrc    CSR_MSTATUS, t0
    SWY
    lly     t1, xm_dead
    yaddi   t2, t1, 1
    csrw    CSR_MEPC, t2            // odd capability write: tag cleared
    csrr    t3, CSR_MEPC
    ytagr   t3, t3
    CHKI    t3, 0
    SWI
    // MPIE = 0: an interrupt taken at the untagged target before the
    // fetch fault would correctly save an untagged mepc
    li      t0, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPIE
    csrc    CSR_MSTATUS, t0
    GUARD_FULL_AT xm_l1, mret
    mv      t3, s8
    CHKI    t3, CAUSE_CHERI_FETCH
    mv      t3, s9
    CHKI    t3, 0
    SIG     s8
    li      t0, MSTATUS_MIE
    csrs    CSR_MSTATUS, t0
    OP_END
xm_dead:
    .4byte  0

    .balign 4
op_xepc_s:
    li      t0, MSTATUS_SIE
    csrc    CSR_SSTATUS, t0
    lla     t1, xs_tgt
    ori     t2, t1, 1
    csrw    CSR_SEPC, t2            // odd XLEN write, integer pointer mode or Y off
    csrr    t3, CSR_SEPC
    CHK     t3, t1
    li      t0, MSTATUS_SPP | MSTATUS_SPIE
    csrs    CSR_SSTATUS, t0
    sret
xs_tgt:
    auipc   t4, 0                   // SRET arrived at the even address
    mv      t3, t4
    CHK     t3, t1
    ecall
#endif /* HYB */

// ==========================================================================
// Trap handlers. Both run their body in capability mode; the
// integer-pointer-mode entries (hybrid) switch as their first instruction. They
// save what they use, so an interrupt is invisible to the interrupted code.
// ==========================================================================
    .balign 4
#ifdef HYB
m_trap_int:
    SWY
#endif
m_trap_cap:
    csrrw   sp, CSR_MSCRATCH, sp
    sy      t0, SV_T0(sp)
    sy      t1, SV_T1(sp)
    sy      t2, SV_T2(sp)
    sy      a0, SV_A0(sp)
    sy      a1, SV_A1(sp)
    sy      a2, SV_A2(sp)
    sy      a3, SV_A3(sp)
    sy      t3, SV_T3(sp)
    sy      ra, SV_RA(sp)
    csrr    t0, CSR_MCAUSE
    csrr    t1, CSR_MEPC
    csrr    a1, CSR_MSTATUS
    srli    a1, a1, 11
    andi    a1, a1, 3
    bltz    t0, m_irq
    li      t2, 3
    beq     t0, t2, m_ebreak
    li      t2, CAUSE_CHERI_FETCH
    beq     t0, t2, 1f
    jal     ra, chk_epc
    bnez    a0, m_abort
1:  li      t2, CAUSE_ECALL_U
    beq     t0, t2, m_ecall
    li      t2, CAUSE_ECALL_S
    beq     t0, t2, m_ecall
    li      t2, CAUSE_ECALL_M
    beq     t0, t2, m_ecall
    beqz    s7, m_unexp
    mv      s8, t0
    csrr    s9, CSR_MTVAL
    ymv     s10, t1
    addi    s11, s11, 1
    ytagr   t2, s7
    bnez    t2, 2f
    yaddrw  t1, t1, s7
    j       3f
2:  ymv     t1, s7
3:  li      s7, 0
    csrw    CSR_MEPC, t1
    j       m_exit
m_ecall:
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    csrw    CSR_MEPC, s5
    li      s7, 0
    j       m_exit
m_irq:
    slli    t2, t0, 1
    srli    t2, t2, 1
    li      a0, IRQ_STI
    bne     t2, a0, m_badirq
    jal     ra, chk_epc
    bnez    a0, m_abort
    ld      t2, VAR_IRQS_M(sp)
    addi    t2, t2, 1
    sd      t2, VAR_IRQS_M(sp)
    jal     ra, irq_rearm
#ifdef HYB
    andi    a1, a0, 1
    beqz    a1, m_exit_v
    // part of the handler in integer pointer mode: an odd XLEN mepc write
    csrr    a2, CSR_DDC
    sy      a2, SV_DDC(sp)
    csrw    CSR_DDC, gp
    SWI
    csrr    a1, CSR_MEPC
    ori     a2, a1, 1
    csrw    CSR_MEPC, a2
    csrr    a2, CSR_MEPC
    SWY
    ly      t1, SV_DDC(sp)
    csrw    CSR_DDC, t1
    csrr    t1, CSR_MEPC
    ytagr   t2, t1
    bne     a2, a1, m_v2_addr
    li      a1, 1
    bne     t2, a1, m_v2_tag
    ld      t2, VAR_HBODY(sp)
    addi    t2, t2, 1
    sd      t2, VAR_HBODY(sp)
#endif
    j       m_exit_v
m_exit:
    jal     ra, rng_h
m_exit_v:
    srli    t0, a0, 1
    andi    t0, t0, 1
    ly      t1, SV_T1(sp)
    ly      t2, SV_T2(sp)
    ly      a0, SV_A0(sp)
    ly      a1, SV_A1(sp)
    ly      a2, SV_A2(sp)
    ly      a3, SV_A3(sp)
    ly      t3, SV_T3(sp)
    ly      ra, SV_RA(sp)
    bnez    t0, 4f
    ly      t0, SV_T0(sp)
    csrrw   sp, CSR_MSCRATCH, sp
    mret
4:  ly      t0, SV_T0(sp)
    csrrw   sp, CSR_MSCRATCH, sp
#ifdef HYB
    SWI                             // integer pointer mode right before MRET
    mret
    REGION_START
#else
    mret
#endif

#ifdef HYB
m_v2_addr:
    li      a0, ID_V2_ADDR
    j       m_abort
m_v2_tag:
    mv      a1, t2
    li      a2, 1
    li      a0, ID_V2_TAG
    j       m_abort
#endif
m_badirq:
    mv      a1, t0
    li      a2, IRQ_STI
    li      a0, ID_IRQ
    j       m_abort
m_ebreak:
    ly      a0, SV_A0(sp)
    ly      a1, SV_A1(sp)
    ly      a2, SV_A2(sp)
    ly      a3, SV_A3(sp)
    j       m_abort
m_unexp:
    mv      a1, t0
    mv      a2, t1
    csrr    a3, CSR_MTVAL
    li      a0, ID_UNEXP
    // fall through
m_abort:
    sd      a0, VAR_AB0(sp)
    sd      a1, VAR_AB1(sp)
    sd      a2, VAR_AB2(sp)
    sd      a3, VAR_AB3(sp)
    csrr    t0, CSR_MCAUSE
    sd      t0, VAR_AB_CAUSE(sp)
    csrr    t0, CSR_MEPC
    sd      t0, VAR_AB_EPC(sp)
    csrr    t0, CSR_MTVAL
    sd      t0, VAR_AB_TVAL(sp)
    li      t0, -1
    csrw    CSR_STIMECMP, t0
    csrw    CSR_MIE, zero
#ifdef HYB
    csrw    CSR_DDC, gp
    SWI
    lla     sp, _stack_top
#else
    DSYM    sp, _stack_top
#endif
    DBLK    a5, MCB_ADDR
    ADR     a0, str_fail
    mv      a3, tp
    jal     ra, pr_kv
    ADR     a0, str_seed+1
    ld      a3, VAR_SEED(a5)
    jal     ra, pr_kv
    ADR     a0, str_op
    mv      a3, s4
    jal     ra, pr_kv
    ADR     a0, str_chk
    ld      a3, VAR_AB0(a5)
    jal     ra, pr_kv
    ADR     a0, str_got
    ld      a3, VAR_AB1(a5)
    jal     ra, pr_kv
    ADR     a0, str_exp
    ld      a3, VAR_AB2(a5)
    jal     ra, pr_kv
    ADR     a0, str_xtra
    ld      a3, VAR_AB3(a5)
    jal     ra, pr_kv
    ADR     a0, str_mcause
    ld      a3, VAR_AB_CAUSE(a5)
    jal     ra, pr_kv
    ADR     a0, str_mepc
    ld      a3, VAR_AB_EPC(a5)
    jal     ra, pr_kv
    ADR     a0, str_mtval
    ld      a3, VAR_AB_TVAL(a5)
    jal     ra, pr_kv
    li      a1, 10
    jal     ra, rvy_putc
    li      s6, 1
    j       rvy_finish

    .balign 4
#ifdef HYB
s_trap_int:
    SWY
#else
    REGION_START
#endif
s_trap_cap:
    csrrw   sp, CSR_SSCRATCH, sp
    sy      t0, SV_T0(sp)
    sy      t1, SV_T1(sp)
    sy      t2, SV_T2(sp)
    sy      a0, SV_A0(sp)
    sy      a1, SV_A1(sp)
    sy      a2, SV_A2(sp)
    sy      a3, SV_A3(sp)
    sy      t3, SV_T3(sp)
    sy      ra, SV_RA(sp)
    csrr    t0, CSR_SCAUSE
    csrr    t1, CSR_SEPC
    csrr    a1, CSR_SSTATUS
    srli    a1, a1, 8
    andi    a1, a1, 1
    bltz    t0, s_irq
    jal     ra, chk_epc
    bnez    a0, s_fail
    beqz    s7, s_unexp
    mv      s8, t0
    csrr    s9, CSR_STVAL
    ymv     s10, t1
    addi    s11, s11, 1
    ytagr   t2, s7
    bnez    t2, 2f
    yaddrw  t1, t1, s7
    j       3f
2:  ymv     t1, s7
3:  li      s7, 0
    csrw    CSR_SEPC, t1
    jal     ra, rng_h
    j       s_exit_v
s_irq:
    slli    t2, t0, 1
    srli    t2, t2, 1
    li      a0, IRQ_STI
    bne     t2, a0, s_badirq
    jal     ra, chk_epc
    bnez    a0, s_fail
    DBLK    t2, MCB_ADDR
    ld      a0, VAR_IRQS_S(t2)
    addi    a0, a0, 1
    sd      a0, VAR_IRQS_S(t2)
    jal     ra, irq_rearm
#ifdef HYB
    andi    a1, a0, 1
    beqz    a1, s_exit_v
    csrr    a2, CSR_DDC
    sy      a2, SV_DDC(sp)
    csrw    CSR_DDC, gp
    SWI
    csrr    a1, CSR_SEPC
    ori     a2, a1, 1
    csrw    CSR_SEPC, a2
    csrr    a2, CSR_SEPC
    SWY
    ly      t1, SV_DDC(sp)
    csrw    CSR_DDC, t1
    csrr    t1, CSR_SEPC
    ytagr   t2, t1
    bne     a2, a1, s_v2_addr
    li      a1, 1
    bne     t2, a1, s_v2_tag
    DBLK    t2, MCB_ADDR
    ld      a1, VAR_HBODY(t2)
    addi    a1, a1, 1
    sd      a1, VAR_HBODY(t2)
#endif
s_exit_v:
    srli    t0, a0, 1
    andi    t0, t0, 1
    ly      t1, SV_T1(sp)
    ly      t2, SV_T2(sp)
    ly      a0, SV_A0(sp)
    ly      a1, SV_A1(sp)
    ly      a2, SV_A2(sp)
    ly      a3, SV_A3(sp)
    ly      t3, SV_T3(sp)
    ly      ra, SV_RA(sp)
    bnez    t0, 4f
    ly      t0, SV_T0(sp)
    csrrw   sp, CSR_SSCRATCH, sp
    sret
4:  ly      t0, SV_T0(sp)
    csrrw   sp, CSR_SSCRATCH, sp
#ifdef HYB
    SWI                             // integer pointer mode right before SRET
    sret
    REGION_START
#else
    sret
#endif
#ifdef HYB
s_v2_addr:
    li      a0, ID_V2_ADDR
    j       s_fail
s_v2_tag:
    mv      a1, t2
    li      a2, 1
    li      a0, ID_V2_TAG
    j       s_fail
#endif
s_badirq:
    mv      a1, t0
    li      a2, IRQ_STI
    li      a0, ID_IRQ
    j       s_fail
s_unexp:
    mv      a1, t0
    mv      a2, t1
    csrr    a3, CSR_STVAL
    li      a0, ID_SUNEXP
s_fail:
    ebreak                          // to M, which reports and stops

// chk_epc: t1 = xepc (whole), a1 = privilege the trap came from. The tag
// must be set, and (Zyhybrid) P must be the mode of the code at that
// address, or the entry P of a privilege whose Y enable is 0. Returns
// a0 = 0, or a failure number with a1 = got, a2 = expected, a3 = address.
// Clobbers t2, a0-a3, t3.
chk_epc:
    ytagr   a0, t1
    li      a2, 1
    bne     a0, a2, 9f
#ifdef HASP
    ymoder  a0, t1
#ifdef HYB
    DBLK    t2, MCB_ADDR
    li      a2, 3
    beq     a1, a2, 2f
    li      a2, 1
    bne     a1, a2, 1f
    ld      a2, VAR_EFFY_S(t2)
    bnez    a2, 2f
    ld      a2, VAR_EXP_P_S(t2)
    j       5f
1:  ld      a2, VAR_EFFY_U(t2)
    bnez    a2, 2f
    ld      a2, VAR_EXP_P_U(t2)
    j       5f
2:  lly     t2, caprange_begin
    lly     a1, caprange_end
    li      a2, 1
3:  bgeu    t2, a1, 5f
    ld      a3, 0(t2)
    bltu    t1, a3, 5f
    ld      a3, 8(t2)
    yaddi   t2, t2, 16
    bgeu    t1, a3, 3b
    li      a2, 0
#else
    li      a2, 0
#endif
5:  bne     a0, a2, 8f
#endif
    li      a0, 0
    ret
#ifdef HASP
8:  mv      a1, a0
    mv      a3, t1
    li      a0, ID_EPC_P
    ret
#endif
9:  mv      a1, a0
    mv      a3, t1
    li      a0, ID_EPC_TAG
    ret

// rng_h: advance the handlers' generator; a0 = random bits. irq_rearm: the
// same, and set stimecmp to time + a random delay. Clobber t2, a1, a2.
rng_h:
    DBLK    t2, MCB_ADDR
    ld      a0, VAR_IRQ_RNG(t2)
    slli    a1, a0, 13
    xor     a0, a0, a1
    srli    a1, a0, 7
    xor     a0, a0, a1
    slli    a1, a0, 17
    xor     a0, a0, a1
    sd      a0, VAR_IRQ_RNG(t2)
    srli    a0, a0, 32
    ret
irq_rearm:
    ymv     a2, ra
    jal     ra, rng_h
    ymv     ra, a2
    ld      a1, VAR_STORM(t2)
    bnez    a1, 1f
    li      a2, IRQ_MASK
    and     a1, a0, a2
    li      a2, IRQ_MIN
    add     a1, a1, a2
    j       2f
1:  andi    a1, a0, STORM_MASK
    addi    a1, a1, STORM_MIN
2:  srli    a0, a0, 12
    csrr    a2, CSR_TIME
    add     a2, a2, a1
    csrw    CSR_STIMECMP, a2
    ret
#ifdef HYB
    REGION_END
#endif

    .section .init, "ax"
    .pushsection .rodata.caprange, "a"
caprange_end:
    .popsection
    TEST_END
