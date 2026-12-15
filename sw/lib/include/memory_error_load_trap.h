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

#ifndef MEMORY_ERROR_LOAD_TRAP_H
#define MEMORY_ERROR_LOAD_TRAP_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "csr.h"

#define MEMORY_ERROR_LOAD_ACCESS_FAULT 5ul

typedef struct {
    uintptr_t pc;
    uintptr_t address;
    unsigned long cause;
} memory_error_load_trap_t;

/* Save an armed demand-load fault, then skip the explicit 32-bit LD once. */
static inline bool memory_error_skip_faulting_ld(unsigned long cause,
                                                 volatile uint32_t *expected,
                                                 volatile uint32_t *faults,
                                                 volatile memory_error_load_trap_t *capture)
{
    if (cause != MEMORY_ERROR_LOAD_ACCESS_FAULT || !*expected)
        return false;

    uintptr_t pc = csr_read(mepc);
    if (capture != NULL) {
        capture->pc = pc;
        capture->address = csr_read(mtval);
        capture->cause = cause;
    }

    *expected = 0;
    ++*faults;
    csr_write(mepc, pc + 4);
    return true;
}

#endif /* MEMORY_ERROR_LOAD_TRAP_H */
