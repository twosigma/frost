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

/*
 *    Copyright (c) 2026 John Goodacre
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

#include <stdint.h>

#include "csr.h"
#include "uart.h"

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#define FROST_DDR_CAPACITY_LOG2_BYTES 31
#endif

#include "../../common/ddr_layout.h"

/* The probe sits at the lower of 4 GiB and the end of DDR, which the tag table
 * of an RVY design would cover up to 2 GiB of DDR. */
#if defined(FROST_RVY_TAG_TABLE) && FROST_DDR_CAPACITY_LOG2_BYTES <= 31
#error This probe needs its page of DDR outside the capability tag table
#endif

#define ROOT_PA 0x81000000ul
#define SECOND_PA 0x81004000ul
#define FIRST_VA 0x40000000ul
#define PTE_PPN(pa) (((pa) >> 12) << 10)
#define PTE_V 1ul
#define PTE_EXEC (PTE_V | (1ul << 3) | (1ul << 6)) /* X, A */

/* The physical successor of the final line can lie outside DDR even though the
 * next virtual page maps to another valid DDR line. Demand both words of the
 * final window. */
static int translated_straddle(uintptr_t first_pa)
{
    volatile unsigned long *root = (volatile unsigned long *) ROOT_PA;
    volatile unsigned long *l1 = root + 512;
    volatile unsigned long *l0 = l1 + 512;
    volatile uint32_t *first = (volatile uint32_t *) first_pa;
    volatile uint32_t *second = (volatile uint32_t *) SECOND_PA;
    for (unsigned i = 0; i < 512; ++i) {
        root[i] = l1[i] = l0[i] = 0;
    }
    root[1] = PTE_PPN(ROOT_PA + 0x1000) | PTE_V;
    l1[0] = PTE_PPN(ROOT_PA + 0x2000) | PTE_V;
    l0[0] = PTE_PPN(first_pa) | PTE_EXEC;
    l0[1] = PTE_PPN(SECOND_PA) | PTE_EXEC;
    first[0] = 0x00050067u;    /* jalr x0,0(a0) to the protected entry */
    first[1023] = 0x05130001u; /* c.nop, then low half of addi a0,x0,42 */
    second[0] = 0x000102a0u;   /* high half, then c.nop */
    second[1] = 0x00000073u;   /* ecall */

    unsigned long old_mtvec = csr_read(mtvec);
    csr_write(medeleg, 0);
    __asm__ volatile("fence rw,rw\nfence.i" ::: "memory");
    csr_write(satp, (8ul << 60) | (ROOT_PA >> 12));
    csr_clear(mstatus, 0x1800ul);
    csr_set(mstatus, 0x800ul);
    csr_write(mepc, FIRST_VA);
    /* Return directly to the M-mode continuation on the supervisor ECALL. */
    unsigned long marker;
    __asm__ volatile("sfence.vma\n"
                     "mv a0, %1\n"
                     "la t0, 1f\n"
                     "csrw mtvec, t0\n"
                     "mret\n"
                     ".balign 4\n"
                     "1: mv %0, a0\n"
                     : "=r"(marker)
                     : "r"(FIRST_VA + 0xffcul)
                     : "t0", "a0", "memory");
    csr_write(mtvec, old_mtvec);
    __asm__ volatile("csrw satp, zero\nsfence.vma" ::: "memory");
    unsigned long cause = csr_read(mcause);
    unsigned long epc = csr_read(mepc);
    uart_printf("Sv39 straddle cause=%lu epc=%lx a0=%lu\n", cause, epc, marker);
    return cause == 9 && epc == FIRST_VA + 0x1004 && marker == 42;
}

int main(void)
{
    /* The control keeps the same entry address and extends the aperture. */
    const uintptr_t boundary =
        FROST_DDR_RAW_END < 0x100000000ul ? FROST_DDR_RAW_END : 0x100000000ul;
    const uintptr_t entry = boundary - 32;
    volatile uint32_t *code = (volatile uint32_t *) entry;
    code[0] = 0x00250513u; /* addi a0,a0,2 */
    code[1] = 0x00008067u; /* ret */
    __asm__ volatile("fence rw,rw\nfence.i" ::: "memory");
    uint64_t (*function)(uint64_t) = (uint64_t (*)(uint64_t)) entry;
    uint64_t result = function(40);
    uart_printf("Fetch at %lx returned %lu\n", (unsigned long) entry, (unsigned long) result);
    int demand_ok = translated_straddle(boundary - 4096);
    uart_printf(result == 42 && demand_ok ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;) {
    }
}
