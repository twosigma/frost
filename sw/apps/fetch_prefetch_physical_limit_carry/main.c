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

#include "uart.h"

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#define FROST_DDR_CAPACITY_LOG2_BYTES 31
#endif

#define DDR_BASE 0x80000000ul
#define DDR_END (DDR_BASE + (1ul << FROST_DDR_CAPACITY_LOG2_BYTES))

int main(void)
{
    /* The control keeps the same entry address and extends the aperture. */
    const uintptr_t boundary = DDR_END < 0x100000000ul ? DDR_END : 0x100000000ul;
    const uintptr_t entry = boundary - 32;
    volatile uint32_t *code = (volatile uint32_t *) entry;
    code[0] = 0x00250513u; /* addi a0,a0,2 */
    code[1] = 0x00008067u; /* ret */
    __asm__ volatile("fence rw,rw\nfence.i" ::: "memory");
    uint64_t (*function)(uint64_t) = (uint64_t (*)(uint64_t)) entry;
    uint64_t result = function(40);
    uart_printf("Fetch at %lx returned %lu\n", (unsigned long) entry, (unsigned long) result);
    uart_printf(result == 42 ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;) {
    }
}
