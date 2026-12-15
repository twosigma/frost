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

// FROST riscv_test.h for the riscv-tests ISA tests
//
// Replaces riscv-tests/env/p/riscv_test.h. Tests report <<PASS>> or <<FAIL>>
// on the UART at 0x40000000 instead of through tohost. FROST has one hart,
// with M, S, and U modes.

#ifndef _FROST_RISCV_TEST_H
#define _FROST_RISCV_TEST_H

#include "encoding.h"

//-----------------------------------------------------------------------
// TESTNUM register: gp (x3), as upstream
//-----------------------------------------------------------------------
#define TESTNUM gp

//-----------------------------------------------------------------------
// Begin/End macros
// These define an `init` assembly macro that RVTEST_CODE_BEGIN invokes.
//-----------------------------------------------------------------------

#ifndef FROST_M_EXIT
#define FROST_M_EXIT CAUSE_MACHINE_ECALL
#endif

#define RVTEST_RV64U                                                                               \
    .set _frost_exit_cause, CAUSE_USER_ECALL;                                                      \
    .macro init;                                                                                   \
    .endm

#define RVTEST_RV64UF                                                                              \
    .set _frost_exit_cause, CAUSE_USER_ECALL;                                                      \
    .macro init;                                                                                   \
    RVTEST_FP_ENABLE;                                                                              \
    .endm

#define RVTEST_RV64UV                                                                              \
    .set _frost_exit_cause, CAUSE_USER_ECALL;                                                      \
    .macro init;                                                                                   \
    RVTEST_VECTOR_ENABLE;                                                                          \
    .endm

#define RVTEST_RV64UVX                                                                             \
    .set _frost_exit_cause, CAUSE_USER_ECALL;                                                      \
    .macro init;                                                                                   \
    RVTEST_ZVE32X_ENABLE;                                                                          \
    .endm

#define RVTEST_RV64M                                                                               \
    .set _frost_exit_cause, FROST_M_EXIT;                                                          \
    .macro init;                                                                                   \
    RVTEST_ENABLE_MACHINE;                                                                         \
    .endm

#define RVTEST_RV64S                                                                               \
    .set _frost_exit_cause, CAUSE_SUPERVISOR_ECALL;                                                \
    .macro init;                                                                                   \
    RVTEST_ENABLE_SUPERVISOR;                                                                      \
    .endm

//-----------------------------------------------------------------------
// Helper macros
//-----------------------------------------------------------------------

#define RVTEST_ENABLE_MACHINE                                                                      \
    li a0, MSTATUS_MPP;                                                                            \
    csrs mstatus, a0;

/* As upstream: MPP = S, and the supervisor software and timer interrupts
 * delegated (the rv64si tests assume both). */
#define RVTEST_ENABLE_SUPERVISOR                                                                   \
    li a0, MSTATUS_MPP &(MSTATUS_MPP >> 1);                                                        \
    csrs mstatus, a0;                                                                              \
    li a0, SIP_SSIP | SIP_STIP;                                                                    \
    csrs mideleg, a0;

#define RVTEST_FP_ENABLE                                                                           \
    li a0, MSTATUS_FS &(MSTATUS_FS >> 1);                                                          \
    csrs mstatus, a0;                                                                              \
    csrwi fcsr, 0

/* As upstream: the vector tests need FS and VS on and vcsr cleared. */
#define RVTEST_VECTOR_ENABLE                                                                       \
    li a0, (MSTATUS_VS & (MSTATUS_VS >> 1)) | (MSTATUS_FS & (MSTATUS_FS >> 1));                   \
    csrs mstatus, a0;                                                                              \
    csrwi fcsr, 0;                                                                                 \
    csrwi vcsr, 0;

#define RVTEST_ZVE32X_ENABLE                                                                       \
    li a0, MSTATUS_VS &(MSTATUS_VS >> 1);                                                          \
    csrs mstatus, a0;                                                                              \
    csrwi vcsr, 0;

#define INIT_XREG                                                                                  \
    li x1, 0;                                                                                      \
    li x2, 0;                                                                                      \
    li x3, 0;                                                                                      \
    li x4, 0;                                                                                      \
    li x5, 0;                                                                                      \
    li x6, 0;                                                                                      \
    li x7, 0;                                                                                      \
    li x8, 0;                                                                                      \
    li x9, 0;                                                                                      \
    li x10, 0;                                                                                     \
    li x11, 0;                                                                                     \
    li x12, 0;                                                                                     \
    li x13, 0;                                                                                     \
    li x14, 0;                                                                                     \
    li x15, 0;                                                                                     \
    li x16, 0;                                                                                     \
    li x17, 0;                                                                                     \
    li x18, 0;                                                                                     \
    li x19, 0;                                                                                     \
    li x20, 0;                                                                                     \
    li x21, 0;                                                                                     \
    li x22, 0;                                                                                     \
    li x23, 0;                                                                                     \
    li x24, 0;                                                                                     \
    li x25, 0;                                                                                     \
    li x26, 0;                                                                                     \
    li x27, 0;                                                                                     \
    li x28, 0;                                                                                     \
    li x29, 0;                                                                                     \
    li x30, 0;                                                                                     \
    li x31, 0;

#define CHECK_XLEN                                                                                 \
    li a0, 1;                                                                                      \
    slli a0, a0, 31;                                                                               \
    blez a0, _frost_uart_fail

// The ISA runner requires the last TESTNUM before RVTEST_PASS overwrites it.
// Other users of this header (including generated vector programs) keep
// their original UART protocol.
#ifdef FROST_ISA_WITNESS
#define FROST_SAVE_TESTNUM mv a6, TESTNUM
#define FROST_REPORT_TESTNUM \
    mv t2, a6; \
    jal _frost_print_num
#else
#define FROST_SAVE_TESTNUM
#define FROST_REPORT_TESTNUM
#endif

#define EXTRA_TVEC_USER
#define EXTRA_TVEC_MACHINE
#define EXTRA_INIT
#define EXTRA_INIT_TIMER
#define FILTER_TRAP
#define FILTER_PAGE_FAULT

#define INTERRUPT_HANDLER j other_exception /* No interrupts should occur */

// The pinned DDR dirty.S leaves s0 unused. Expect traps in test 2 (SUM clear),
// test 3 (D clear), then test 4 (misaligned superpage). Its handler checks the
// cause and performs the PTE update and retry. Reject an early pass ECALL and
// a second fault on the retry.
#ifdef FROST_CHECK_RV64SI_DIRTY
#define FROST_DIRTY_ON_TRAP                                                                        \
    addi s0, s0, 1;                                                                                \
    addi t5, s0, 1;                                                                                \
    bne TESTNUM, t5, _frost_uart_fail
#define FROST_DIRTY_ON_PASS                                                                        \
    li t5, 3;                                                                                      \
    bne s0, t5, _frost_uart_fail
#else
#define FROST_DIRTY_ON_TRAP
#define FROST_DIRTY_ON_PASS
#endif

//-----------------------------------------------------------------------
// RVTEST_CODE_BEGIN
//
// Provides _start, trap vector, and reset vector.
// Only the shared exit ECALL can pass. rv64mi/scall also issues an ECALL
// in U-mode and checks its saved PC and cause in mtvec_handler. Preserve
// t0-t2 for that handler and the other tests that supply a trap vector.
//-----------------------------------------------------------------------

// Large RVV tests can end more than 1 MiB from the exit handlers. Keep
// branches local and use AUIPC/JALR with the handlers' scratch register.
// Relaxing the pair to C.J even under .option norvc can leave too little
// padding for the aligned trap handler in rv64mi/ma_addr.
#define FROST_EXIT_JUMP(target)                                                                    \
    .option push;                                                                                  \
    .option norelax;                                                                               \
    jump target, t5;                                                                               \
    .option pop

#ifdef FROST_MI_SCALL
#define FROST_BODY_ECALL _frost_test_trap
// The upstream handler compares against a dynamic expectation that allows
// machines without U-mode. Require the U trap here, before the exit ECALL
// overwrites its CSRs. A direct jump to pass must also fail.
#define FROST_CHECK_BODY                                                                           \
    csrr t5, mcause;                                                                               \
    li t6, CAUSE_USER_ECALL;                                                                       \
    bne t5, t6, 1f;                                                                                \
    csrr t5, mepc;                                                                                 \
    la t6, do_scall;                                                                               \
    beq t5, t6, 2f;                                                                                \
    1: FROST_EXIT_JUMP(_frost_uart_fail);                                                          \
    2:
#else
#define FROST_BODY_ECALL other_exception
#ifdef FROST_UNNUMBERED_TEST
#define FROST_CHECK_BODY
#else
#define FROST_CHECK_BODY                                                                           \
    bnez TESTNUM, 1f;                                                                              \
    FROST_EXIT_JUMP(_frost_uart_fail);                                                             \
    1:
#endif
#endif

#define FROST_CHECK_EXIT_REGS                                                                      \
    li t6, 93;                                                                                     \
    bne a7, t6, _frost_uart_fail;                                                                  \
    bnez a0, _frost_uart_fail;                                                                     \
    li t6, 1;                                                                                      \
    bne TESTNUM, t6, _frost_uart_fail

// rv64si/csr issues another RVTEST_PASS in stvec_handler on a user ECALL.
// Validate the original exit before that handler replaces the registers.
#ifdef FROST_S_CSR
#define FROST_STVEC _frost_csr_relay
#define FROST_CSR_RELAY                                                                            \
    .align 2;                                                                                      \
    _frost_csr_relay:                                                                              \
    csrr t5, scause;                                                                               \
    li t6, CAUSE_USER_ECALL;                                                                       \
    bne t5, t6, stvec_handler;                                                                     \
    csrr t5, sepc;                                                                                 \
    la t6, _frost_exit_ecall;                                                                      \
    bne t5, t6, _frost_uart_fail;                                                                  \
    FROST_CHECK_EXIT_REGS;                                                                         \
    j stvec_handler
#else
#define FROST_STVEC stvec_handler
#define FROST_CSR_RELAY
#endif

#define RVTEST_CODE_BEGIN                                                                          \
    .section .text.init;                                                                           \
    .align 6;                                                                                      \
    .weak stvec_handler;                                                                           \
    .weak mtvec_handler;                                                                           \
    .globl _start;                                                                                 \
    _start:                                                                                        \
    /* reset vector */                                                                             \
    j reset_vector;                                                                                \
    .align 2;                                                                                      \
    trap_vector:                                                                                   \
    csrr t5, mepc;                                                                                 \
    la t6, _frost_exit_ecall;                                                                      \
    beq t5, t6, _frost_exit_handler;                                                               \
    csrr t5, mcause;                                                                               \
    li t6, CAUSE_USER_ECALL;                                                                       \
    beq t5, t6, FROST_BODY_ECALL;                                                                  \
    li t6, CAUSE_SUPERVISOR_ECALL;                                                                 \
    beq t5, t6, FROST_BODY_ECALL;                                                                  \
    li t6, CAUSE_MACHINE_ECALL;                                                                    \
    beq t5, t6, FROST_BODY_ECALL;                                                                  \
    _frost_test_trap:                                                                              \
    /* if an mtvec_handler is defined, jump to it */                                               \
    FROST_DIRTY_ON_TRAP;                                                                           \
    la t5, mtvec_handler;                                                                          \
    beqz t5, 1f;                                                                                   \
    jr t5;                                                                                         \
    /* was it an interrupt or an exception? */                                                     \
    1 : csrr t5, mcause;                                                                           \
    bgez t5, handle_exception;                                                                     \
    INTERRUPT_HANDLER;                                                                             \
    handle_exception:                                                                              \
    other_exception:                                                                               \
    /* unhandled exception: mark as fail */                                                        \
    ori TESTNUM, TESTNUM, 1337;                                                                    \
    j _frost_uart_fail;                                                                            \
                                                                                                   \
    _frost_exit_ecall:                                                                             \
    ecall;                                                                                         \
    j _frost_uart_fail;                                                                            \
    _frost_exit_handler:                                                                           \
    csrr t5, mcause;                                                                               \
    li t6, _frost_exit_cause;                                                                      \
    bne t5, t6, _frost_uart_fail;                                                                  \
    FROST_CHECK_EXIT_REGS;                                                                         \
                                                                                                   \
    _frost_uart_pass:                                                                              \
    FROST_DIRTY_ON_PASS;                                                                           \
    FROST_REPORT_TESTNUM;                                                                          \
    li t0, 0x40000000;                                                                             \
    li t1, '<';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '<';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'P';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'A';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'S';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'S';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '>';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '>';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '\n';                                                                                   \
    sb t1, 0(t0);                                                                                  \
    _frost_pass_halt:                                                                              \
    j _frost_pass_halt;                                                                            \
                                                                                                   \
    _frost_uart_fail:                                                                              \
    mv t2, gp;                                                                                     \
    jal _frost_print_num;                                                                          \
    j _frost_print_failure;                                                                        \
    _frost_print_num:                                                                              \
    li t0, 0x40000000;                                                                             \
    /* Print the saved test number before the UART verdict. */                \
    li t1, '#';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t3, 28;                                                                                     \
    _frost_fail_pre_hex:                                                                           \
    srl t4, t2, t3;                                                                                \
    andi t4, t4, 0xf;                                                                              \
    li t5, 10;                                                                                     \
    blt t4, t5, _frost_fail_pre_digit;                                                             \
    addi t4, t4, ('a' - 10);                                                                       \
    j _frost_fail_pre_hexout;                                                                      \
    _frost_fail_pre_digit:                                                                         \
    addi t4, t4, '0';                                                                              \
    _frost_fail_pre_hexout:                                                                        \
    sb t4, 0(t0);                                                                                  \
    addi t3, t3, -4;                                                                               \
    bge t3, zero, _frost_fail_pre_hex;                                                             \
    li t1, ' ';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    ret;                                                                                           \
    _frost_print_failure:                                                                          \
    li t1, '<';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '<';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'F';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'A';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'I';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, 'L';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '>';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '>';                                                                                    \
    sb t1, 0(t0);                                                                                  \
    li t1, '\n';                                                                                   \
    sb t1, 0(t0);                                                                                  \
    _frost_fail_halt:                                                                              \
    j _frost_fail_halt;                                                                            \
                                                                                                   \
    FROST_CSR_RELAY;                                                                               \
    reset_vector:                                                                                  \
    INIT_XREG;                                                                                     \
    /* Copy .data from ROM (LMA) to RAM (VMA) */                                                   \
    la t0, __data_load_start;                                                                      \
    la t1, __data_start;                                                                           \
    la t2, __data_end;                                                                             \
    /* DDR already places .data at its run address. */                                            \
    beq t0, t1, _frost_copy_done;                                                                  \
    _frost_copy_data:                                                                              \
    beq t1, t2, _frost_copy_done;                                                                  \
    lw t3, 0(t0);                                                                                  \
    sw t3, 0(t1);                                                                                  \
    addi t0, t0, 4;                                                                                \
    addi t1, t1, 4;                                                                                \
    j _frost_copy_data;                                                                            \
    _frost_copy_done:                                                                              \
    /* Flat loads omit both NOBITS intervals, including in DDR. */                                 \
    la t0, __sbss_start;                                                                           \
    la t1, __sbss_end;                                                                             \
    _frost_clear_sbss:                                                                             \
    beq t0, t1, _frost_clear_sbss_done;                                                            \
    sw zero, 0(t0);                                                                                \
    addi t0, t0, 4;                                                                                \
    j _frost_clear_sbss;                                                                           \
    _frost_clear_sbss_done:                                                                        \
    la t0, __bss_start;                                                                            \
    la t1, __bss_end;                                                                              \
    _frost_clear_bss:                                                                              \
    beq t0, t1, _frost_clear_bss_done;                                                             \
    sw zero, 0(t0);                                                                                \
    addi t0, t0, 4;                                                                                \
    j _frost_clear_bss;                                                                            \
    _frost_clear_bss_done:                                                                         \
    li TESTNUM, 0;                                                                                 \
    la t0, trap_vector;                                                                            \
    csrw mtvec, t0;                                                                                \
    CHECK_XLEN;                                                                                    \
    /* if an stvec_handler is defined, delegate its exceptions to it
     * (as upstream's p env does; the rv64si suite needs it) */                                    \
    la t0, FROST_STVEC;                                                                            \
    beqz t0, _frost_no_stvec;                                                                      \
    csrw stvec, t0;                                                                                \
    li t0, (1 << CAUSE_LOAD_PAGE_FAULT) | (1 << CAUSE_STORE_PAGE_FAULT) |                          \
        (1 << CAUSE_FETCH_PAGE_FAULT) | (1 << CAUSE_MISALIGNED_FETCH) |                            \
        (1 << CAUSE_USER_ECALL) | (1 << CAUSE_BREAKPOINT);                                         \
    csrw medeleg, t0;                                                                              \
    _frost_no_stvec :;                                                                             \
    csrwi mstatus, 0;                                                                              \
    init;                                                                                          \
    EXTRA_INIT;                                                                                    \
    EXTRA_INIT_TIMER;                                                                              \
    la t0, 1f;                                                                                     \
    csrw mepc, t0;                                                                                 \
    csrr a0, mhartid;                                                                              \
    mret;                                                                                          \
    1:

//-----------------------------------------------------------------------
// End Macro
//-----------------------------------------------------------------------

#define RVTEST_CODE_END unimp

//-----------------------------------------------------------------------
// Pass/Fail Macro
//
// Several tests expand RVTEST_PASS more than once. All exits jump to
// the same labeled ECALL with a7=93. Pass requires a0=0 and TESTNUM=1.
// Failure encodes the original test number in a0, including a zero test
// number so a missing body reports failure instead of spinning.
//-----------------------------------------------------------------------

#define RVTEST_PASS                                                                                \
    FROST_CHECK_BODY;                                                                              \
    fence;                                                                                         \
    FROST_SAVE_TESTNUM;                                                                            \
    li TESTNUM, 1;                                                                                 \
    li a7, 93;                                                                                     \
    li a0, 0;                                                                                      \
    FROST_EXIT_JUMP(_frost_exit_ecall)

#define RVTEST_FAIL                                                                                \
    fence;                                                                                         \
    sll TESTNUM, TESTNUM, 1;                                                                       \
    or TESTNUM, TESTNUM, 1;                                                                        \
    li a7, 93;                                                                                     \
    addi a0, TESTNUM, 0;                                                                           \
    FROST_EXIT_JUMP(_frost_exit_ecall)

//-----------------------------------------------------------------------
// Data Section Macro
//-----------------------------------------------------------------------

#define EXTRA_DATA

#define RVTEST_DATA_BEGIN                                                                          \
    EXTRA_DATA                                                                                     \
    .align 4;                                                                                      \
    .global begin_signature;                                                                       \
    begin_signature:

#define RVTEST_DATA_END                                                                            \
    .align 4;                                                                                      \
    .global end_signature;                                                                         \
    end_signature:

#endif // _FROST_RISCV_TEST_H
