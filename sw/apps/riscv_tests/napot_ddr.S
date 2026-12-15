#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.


/* Target adapter for riscv-tests f443f448, ENV=p. Keep the original PTE
 * construction, store and physical checks. No trap is optional. The upstream
 * mtvec_handler can skip to pass on a store fault, so install our own vector
 * before entering the body. Also poison the destination before the store. */
#include "riscv_test.h"

#undef EXTRA_INIT
#define EXTRA_INIT call prepare_napot
#undef RVTEST_PASS
#define RVTEST_PASS j check_napot

#include "riscv-tests/isa/rv64ssvnapot/napot.S"

    .text
    .balign 4
unexpected:
    j _frost_uart_fail

prepare_napot:
    la t0, unexpected
    csrw mtvec, t0
    la s0, my_data
    li t0, 0x1010
    add s1, s0, t0
    li t0, 0x8010
    add s2, s0, t0
    li t0, -1
    sw t0, (s1)
    sw t0, (s2)                  /* upstream initializes this guard to zero */
    li t0, 0x55
    sw t0, 16(s0)                /* ordinary frame for the invalid PPN below */
    ret

check_napot:
    fence rw, rw
    li s3, 0x18000               /* uncopied low RAM, read by cocotb */
    lw t0, (s1)
    sd t0, 0(s3)
    li t1, 42
    bne t0, t1, unexpected
    lw t0, (s2)
    sd t0, 8(s3)
    bnez t0, unexpected

    /* Keep N set but change PPN[3:0] from 8 to 0 (reserved). */
    la t0, page_table
    ld t1, 8(t0)
    li t2, 8 << PTE_PPN_SHIFT
    xor t1, t1, t2
    sd t1, 8(t0)
    sfence.vma
    la t0, invalid_n_trap
    csrw mtvec, t0
    li a0, MY_VA
    li a1, 77
    li t0, MSTATUS_MPRV
    csrs mstatus, t0             /* MPP=S and SUM=1 from napot.S */
invalid_n_store:
    sw a1, (a0)
    j unexpected

    .balign 4
invalid_n_trap:
    la t0, unexpected
    csrw mtvec, t0
    li t0, MSTATUS_MPRV
    csrc mstatus, t0
    csrr t0, mcause
    sd t0, 16(s3)
    li t1, CAUSE_STORE_PAGE_FAULT
    bne t0, t1, unexpected
    csrr t0, mepc
    la t1, invalid_n_store
    bne t0, t1, unexpected
    csrr t0, mtval
    sd t0, 24(s3)
    li t1, MY_VA
    bne t0, t1, unexpected
    lw t0, (s1)
    sd t0, 32(s3)
    lw t0, (s2)
    sd t0, 40(s3)
    lw t0, 16(s0)
    sd t0, 48(s3)
    fence iorw, iorw
    j _frost_uart_pass
