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
 * Directed CSR read-modify-write test.
 *
 * Checks that csrrw/csrrs/csrrc return the old CSR value in rd and write the
 * new value, including the same-register swap at trap entry in OpenSBI and
 * M-mode Linux (`csrrw tp, mscratch, tp`), and that the write-only mperfctl
 * profiling control follows the same new-value semantics. The mperfctl check
 * needs a core built with the profiling counters (PERF_COUNTERS=1). Each
 * check reports over UART, and the run ends with <<PASS>> or <<FAIL>>.
 *
 * The test also builds as RVY pure-capability code: the cached load takes its
 * pointer from pointer.h, as a pointer cannot be cast from an address there.
 */

#include <stdint.h>

#include "pointer.h"
#include "tomasulo_profile.h"

static int g_ok = 1;

static void check(const char *name, uint64_t got, uint64_t want)
{
    int ok = (got == want);
    if (!ok)
        g_ok = 0;
    uart_printf("%s %s: got=%016lx want=%016lx\n", ok ? "[PASS]" : "[FAIL]", name, got, want);
}

static inline uint64_t rd_scratch(void)
{
    uint64_t v;
    __asm__ volatile("csrr %0, mscratch" : "=r"(v));
    return v;
}

static inline void wr_scratch(uint64_t v)
{
    __asm__ volatile("csrw mscratch, %0" : : "r"(v));
}

static inline void perf_ctl_set(uint32_t mask)
{
    __asm__ volatile("csrrs x0, %0, %1" : : "i"(CSR_MPERFCTL), "r"(mask));
}

static inline void perf_ctl_clear(uint32_t mask)
{
    __asm__ volatile("csrrc x0, %0, %1" : : "i"(CSR_MPERFCTL), "r"(mask));
}

static uint32_t read_perf_counter_low(uint32_t index)
{
    csr_write_imm(CSR_MPERFSEL, index);
    return csr_read_imm(CSR_MPERFDATA);
}

int main(void)
{
    uint64_t old, cur, swapped;
    uint32_t previous_accesses, current_accesses;

    uart_printf("\n=== CSR read-modify-write directed test ===\n");

    /* csrrw: rd <- old(CSR); CSR <- rs1 */
    wr_scratch(0x5a3bc82dAAAA1111ull);
    __asm__ volatile("li t0, 0x82960fa5BBBB2222\n\tcsrrw %0, mscratch, t0" : "=r"(old) : : "t0");
    cur = rd_scratch();
    check("csrrw returns old", old, 0x5a3bc82dAAAA1111ull);
    check("csrrw writes new", cur, 0x82960fa5BBBB2222ull);

    /* csrrs: rd <- old; CSR <- old | rs1 */
    wr_scratch(0xa0513c87F0F0F0F0ull);
    __asm__ volatile("li t0, 0x5faec3780F0F0F0F\n\tcsrrs %0, mscratch, t0" : "=r"(old) : : "t0");
    cur = rd_scratch();
    check("csrrs returns old", old, 0xa0513c87F0F0F0F0ull);
    check("csrrs sets bits", cur, 0xFFFFFFFFFFFFFFFFull);

    /* csrrc: rd <- old; CSR <- old & ~rs1 */
    wr_scratch(0xFFFFFFFFFFFFFFFFull);
    __asm__ volatile("li t0, 0x63782d510F0F0F0F\n\tcsrrc %0, mscratch, t0" : "=r"(old) : : "t0");
    cur = rd_scratch();
    check("csrrc returns old", old, 0xFFFFFFFFFFFFFFFFull);
    check("csrrc clears bits", cur, 0x9c87d2aeF0F0F0F0ull);

    /* csrrw with x0 as destination still writes the CSR, same as csrw. */
    wr_scratch(0x5e3dc97a12345678ull);
    __asm__ volatile("li t0, 0xd2c135ae9ABCDEF0\n\tcsrrw x0, mscratch, t0" : : : "t0");
    cur = rd_scratch();
    check("csrrw x0-dest still writes", cur, 0xd2c135ae9ABCDEF0ull);

    /* The trap-entry pattern, with t0 for tp: `csrrw t0, mscratch, t0` names
     * one register as both rd and rs1, an atomic swap. After it,
     * t0 <- old(CSR), CSR <- old(t0). */
    wr_scratch(0x91cd8467CAFEBABEull);
    __asm__ volatile("li t0, 0x7a35102fDEADBEEF\n\tcsrrw t0, mscratch, t0\n\tmv %0, t0"
                     : "=r"(swapped)
                     :
                     : "t0");
    cur = rd_scratch();
    check("csrrw swap: reg<-old", swapped, 0x91cd8467CAFEBABEull);
    check("csrrw swap: CSR<-reg", cur, 0x7a35102fDEADBEEFull);

    /*
     * mperfctl reads as zero but obeys the same Zicsr new-value semantics.
     * CSRRC bit 0 must not capture, and CSRRC bit 1 must select the current
     * cache bank rather than treating the raw clear mask as a set command.
     */
    csr_write_imm(CSR_MPERFCTL, 1U);
    (void) *(volatile uint32_t *) frost_ptr(0x80000000u, 4);
    csr_write_imm(CSR_MPERFCTL, 1U);

    perf_ctl_clear(1U);
    perf_ctl_set(2U);
    previous_accesses = read_perf_counter_low(TOMASULO_PERF_L1D_ACCESS);
    perf_ctl_clear(2U);
    current_accesses = read_perf_counter_low(TOMASULO_PERF_L1D_ACCESS);
    check("mperfctl CSRRC uses new value", current_accesses - previous_accesses, 1U);

    uart_printf(g_ok ? "\n<<PASS>>\n" : "\n<<FAIL>>\n");
    for (;;) {
    }
    return 0;
}
