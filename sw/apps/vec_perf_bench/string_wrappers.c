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
#include "../vec_string/string_rvv.h"
#include <stdint.h>

extern uint8_t vstr_text[], vstr_equal_text[];
extern union {
    uint8_t bytes[4096];
    uint64_t u64[512];
} vstr_output;
extern size_t vstr_length;

#define VSTR_EARLY __attribute__((noinline, section(".vstr_early"), aligned(64)))

VSTR_EARLY void compare_v(void)
{
    size_t n = vstr_length;
    long difference = (long) vstr_text[0] - vstr_equal_text[0];
    __asm__ volatile("czero.eqz %0, %0, %1" : "+r"(difference) : "r"(n));
    vstr_output.u64[0] = (uint64_t) difference;
    __asm__ goto("beqz %0, %l[bulk]" : : "r"(difference) : "memory" : bulk);
    return;
bulk:
    if (n)
        vstr_output.u64[0] = (uint64_t) (int64_t) memcmp_rvv_bulk(vstr_text, vstr_equal_text, n);
}
VSTR_EARLY void strlen_v(void)
{
    /* These buffers are separate; start the result store before the load. */
    __asm__ goto(".Lvstr_out%=: auipc a5, %%pcrel_hi(vstr_output)\n\t"
                 "sd zero, %%pcrel_lo(.Lvstr_out%=)(a5)\n\t"
                 ".Lvstr_input%=: auipc a5, %%pcrel_hi(vstr_text)\n\t"
                 "lbu a5, %%pcrel_lo(.Lvstr_input%=)(a5)\n\t"
                 "bnez a5, %l[bulk]"
                 :
                 :
                 : "a5", "memory"
                 : bulk);
    return;
bulk:
    vstr_output.u64[0] = strlen_rvv_bulk((char *) vstr_text);
}
VSTR_EARLY void strchr_v(void)
{
    register unsigned long first __asm__("a5");
    register unsigned long result __asm__("a0");
    register unsigned long out_base __asm__("a4");
    /* Prepare the output address alongside the input load. The shared store
     * and return fit within the first fetch line for hits and empty inputs. */
    __asm__ goto(".Lvstr_search_in%=: auipc a5, %%pcrel_hi(vstr_text)\n\t"
                 ".Lvstr_search_out_base: auipc a4, %%pcrel_hi(vstr_output)\n\t"
                 "lbu a5, %%pcrel_lo(.Lvstr_search_in%=)(a5)\n\t"
                 "li a1, 122\n\t"
                 "li a0, 1\n\t"
                 "beq a5, a1, %l[found]"
                 : "=r"(first), "=r"(result), "=r"(out_base)
                 :
                 : "a1", "memory"
                 : found);
    __asm__ goto("j %l[bulk]" : : : "memory" : bulk);
found:
    /* This relocation uses the address established above. */
    __asm__ volatile("sd %0, %%pcrel_lo(.Lvstr_search_out_base)(%1)"
                     :
                     : "r"(result), "r"(out_base)
                     : "memory");
    return;
bulk:
    if (!first) {
        result = 0;
        goto found;
    }
    const char *p = first ? strchr_rvv_bulk((char *) vstr_text, 'z') : NULL;
    vstr_output.u64[0] = p ? (uint64_t) (p - (char *) vstr_text + 1) : 0;
}
#undef VSTR_EARLY
#define VSTR_EARLY __attribute__((noinline, section(".vstr_early.copy"), aligned(4)))
VSTR_EARLY void strcpy_v(void)
{
    strcpy_rvv((char *) vstr_output.bytes, (char *) vstr_text);
}
