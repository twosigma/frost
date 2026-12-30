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

/* Run only with FROST_WIDE_DDR_TEST's sparse simulation DDR, or a controller
 * with the selected amount of installed memory. This is a CPU-path test, not
 * a substitute for physical-controller or board validation. */
#include "uart.h"
#include <stdint.h>

#ifdef FROST_PA_CHECK_BOUNDARY
#include "ptr_asm.h"
#include "trap.h"
#endif

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#error FROST_DDR_CAPACITY_LOG2_BYTES must match the RTL build
#endif
#if FROST_DDR_CAPACITY_LOG2_BYTES < 30 || FROST_DDR_CAPACITY_LOG2_BYTES > 37
#error DDR aperture must be one of 1..128 GiB
#endif

#include "../../common/ddr_layout.h"

#define DDR_BASE ((uintptr_t) 0x80000000ul)
#define DDR_BYTES ((uintptr_t) 1ul << FROST_DDR_CAPACITY_LOG2_BYTES)

#ifdef FROST_PA_CHECK_BOUNDARY
static volatile unsigned long g_cause;
static volatile unsigned long g_tval;

__attribute__((naked, aligned(4))) static void boundary_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "la   t1, g_cause\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la   t1, g_tval\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "addi t0, t0, 4\n"
                     "csrw mepc, t0\n"
                     "mret\n");
}

static int check_first_invalid_load(void)
{
    uintptr_t previous_mtvec = get_trap_handler();
    g_cause = ~0ul;
    g_tval = ~0ul;
    set_trap_handler(&boundary_trap_handler);
    /* The handler skips this four-byte load. A load into x0 still has to fault. */
    __asm__ volatile(".option push\n.option norvc\nld zero, 0(%0)\n.option pop"
                     :
                     : "r"(FROST_DDR_RAW_END)
                     : "t0", "t1", "memory");
    csr_write_ptr(mtvec, previous_mtvec);

    if (g_cause != EXC_LOAD_ACCESS || g_tval != FROST_DDR_RAW_END) {
        uart_printf("PA width first invalid load at 0x%lx: cause=0x%lx tval=0x%lx\n",
                    (unsigned long) FROST_DDR_RAW_END,
                    g_cause,
                    g_tval);
        return 0;
    }
    return 1;
}
#endif

int main(void)
{
    static const uint64_t patterns[3] = {
        0x0123456789abcdefull, 0xfedcba9876543210ull, 0x5a5aa5a5c3c33c3cull};
    const uintptr_t address[3] = {
        DDR_BASE + 0x2000ul, DDR_BASE + (DDR_BYTES >> 1) + 0x2000ul, FROST_DDR_DATA_END - 64ul};
    int failures = 0;

    for (unsigned i = 0; i < 3; ++i)
        *(volatile uint64_t *) address[i] = patterns[i];
    __asm__ volatile("fence rw,rw" ::: "memory");
    for (unsigned i = 0; i < 3; ++i) {
        uint64_t got = *(volatile uint64_t *) address[i];
        if (got != patterns[i]) {
            uart_printf("PA width load/store %u at 0x%lx failed\n", i, (unsigned long) address[i]);
            failures++;
        }
    }

    /* Byte strobes at the final legal line must not alter another granule. */
    volatile uint8_t *last = (volatile uint8_t *) address[2];
    last[7] = 0x96u;
    uint64_t want = (patterns[2] & 0x00ffffffffffffffull) | 0x9600000000000000ull;
    if (*(volatile uint64_t *) address[2] != want) {
        uart_printf("PA width byte store at 0x%lx failed\n", (unsigned long) address[2]);
        failures++;
    }
    if (*(volatile uint64_t *) address[0] != patterns[0]) {
        uart_printf("PA width low-address alias failed\n");
        failures++;
    }

    /* AMO transport and writeback must retain all address bits. */
    uint64_t old;
    __asm__ volatile("amoadd.d %0, %2, (%1)"
                     : "=r"(old)
                     : "r"(address[2]), "r"((uint64_t) 1)
                     : "memory");
    if (old != want || *(volatile uint64_t *) address[2] != want + 1) {
        uart_printf("PA width AMO at 0x%lx failed\n", (unsigned long) address[2]);
        failures++;
    }

    /* A data-only test cannot find truncation in the instruction-fetch path.
     * Install two different tiny functions at low and high DDR addresses
     * and execute both after the architectural fence.i. */
    const uintptr_t code_addr[2] = {DDR_BASE + 0x3000ul, FROST_DDR_DATA_END - 128ul};
    const uint32_t addi[2] = {0x00150513u, 0x00250513u}; /* addi a0,a0,1/2 */
    for (unsigned i = 0; i < 2; ++i) {
        volatile uint32_t *code = (volatile uint32_t *) code_addr[i];
        code[0] = addi[i];
        code[1] = 0x00008067u; /* ret */
    }
    __asm__ volatile("fence rw,rw\nfence.i" ::: "memory");
    for (unsigned i = 0; i < 2; ++i) {
        uint64_t (*entry)(uint64_t) = (uint64_t (*)(uint64_t)) code_addr[i];
        uint64_t result = entry(40);
        if (result != 41 + i) {
            uart_printf("PA width fetch %u at 0x%lx failed: 0x%lx\n",
                        i,
                        (unsigned long) code_addr[i],
                        (unsigned long) result);
            failures++;
        }
    }

#ifdef FROST_PA_CHECK_BOUNDARY
    failures += !check_first_invalid_load();
#endif
    uart_printf(failures ? "<<FAIL>>\n" : "<<PASS>>\n");
    for (;;) {
    }
}
