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
 *    Copyright (c) 2026 John Goodacre.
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

#ifndef PTR_ASM_H
#define PTR_ASM_H

/**
 * Pointer operations for hand-written assembly inside C sources, spelled once
 * for the integer build and the RVY purecap build (FROST_PURECAP=1).
 *
 * A trap handler or a privilege-switch sequence written in inline assembly
 * moves pointers: the stack pointer, the address of a variable, an exception
 * PC. In the purecap build each of those is a capability, and the integer
 * instruction would drop its tag (addi, mv, la) or half of it (ld, sd). The
 * assembler macros below expand to the integer instruction in the integer
 * build and to the capability instruction in the purecap build:
 *
 *   PTR_LA    rd, symbol       address of a symbol (la / lly, PCC-relative)
 *   PTR_MV    rd, rs           copy (mv / ymv)
 *   PTR_ADDI  rd, rs, imm      add to the address (addi / yaddi)
 *   PTR_LOAD  rd, offset(rs)   load a pointer-sized register slot (ld / ly)
 *   PTR_STORE rs2, offset(rs)  store one (sd / sy)
 *   PTR_BYTES                  the size of such a slot: 8 or 16
 *
 * Use PTR_LOAD and PTR_STORE with slots of PTR_BYTES to save and restore any
 * register of interrupted code: in the purecap build it may hold a capability.
 * CSR instructions need no macro: in the purecap build csrr, csrw and csrrw on
 * mtvec, mepc, mscratch and their supervisor forms move the whole capability.
 *
 * In C:
 *
 *   PTR_ASM_REG                the operand constraint for a pointer in a
 *                              register ("r", or "C" for a capability)
 *   frost_code_here(fn)        fn's address as a value for mtvec, stvec, mepc
 *                              or sepc
 *   csr_write_ptr(csr, ptr)    write a pointer to a CSR (the whole capability)
 *   csr_read_ptr(csr)          read one, as void *
 *
 * A purecap function pointer is a sealed entry capability; a trap or an xRET
 * installs the CSR's capability in PCC as it is. frost_code_here() therefore
 * gives an unsealed capability for fn's address with the running code's own
 * authority (PCC). In the integer build it is fn.
 */

#include <stdint.h>

#ifdef __CHERI_PURE_CAPABILITY__

#define PTR_ASM_REG "C"
#define frost_code_here(fn)                                                                        \
    __builtin_cheri_address_set(__builtin_cheri_program_counter_get(),                             \
                                __builtin_cheri_address_get(fn))

__asm__(".set PTR_BYTES, 16\n"
        ".macro PTR_LA rd, symbol\n lly \\rd, \\symbol\n .endm\n"
        ".macro PTR_MV rd, rs\n ymv \\rd, \\rs\n .endm\n"
        ".macro PTR_ADDI rd, rs, imm\n yaddi \\rd, \\rs, \\imm\n .endm\n"
        ".macro PTR_LOAD rd, slot\n ly \\rd, \\slot\n .endm\n"
        ".macro PTR_STORE rs2, slot\n sy \\rs2, \\slot\n .endm\n");

#else

#define PTR_ASM_REG "r"
#define frost_code_here(fn) ((void *) (uintptr_t) (fn))

__asm__(".set PTR_BYTES, 8\n"
        ".macro PTR_LA rd, symbol\n la \\rd, \\symbol\n .endm\n"
        ".macro PTR_MV rd, rs\n mv \\rd, \\rs\n .endm\n"
        ".macro PTR_ADDI rd, rs, imm\n addi \\rd, \\rs, \\imm\n .endm\n"
        ".macro PTR_LOAD rd, slot\n ld \\rd, \\slot\n .endm\n"
        ".macro PTR_STORE rs2, slot\n sd \\rs2, \\slot\n .endm\n");

#endif

#define csr_write_ptr(csr, ptr)                                                                    \
    do {                                                                                           \
        __asm__ volatile("csrw " #csr ", %0" : : PTR_ASM_REG(ptr) :);                              \
    } while (0)

#define csr_read_ptr(csr)                                                                          \
    ({                                                                                             \
        void *__ptr;                                                                               \
        __asm__ volatile("csrr %0, " #csr : "=" PTR_ASM_REG(__ptr) : :);                           \
        __ptr;                                                                                     \
    })

#endif /* PTR_ASM_H */
