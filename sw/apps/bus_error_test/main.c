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

/* Each registry entry selects a probe and makes one DDR line return SLVERR. */
#include <stdint.h>

#include "csr.h"
#include "memory_error.h"
#include "trap.h"
#include "uart.h"

enum bus_error_case { FETCH_WALK, MISALIGNED_WALK, VECTOR_WALK, PREFETCH_COUNTERS };
#ifndef BUS_ERROR_CASE
#define BUS_ERROR_CASE FETCH_WALK
#endif

#define PAGE_BYTES 4096ul
#define ROOT 0x81000000ul
#define LEVEL1 0x81001000ul
#define LOWER_TABLE 0x81002000ul
#define UPPER_TABLE 0x81003000ul
#define LOWER_FRAME 0x81200000ul
#define UPPER_FRAME (LOWER_FRAME + PAGE_BYTES)
#define ERROR_TABLE 0x83000000ul
#define UPPER_VA 0x00400000ul
#define LOWER_L1_INDEX 1
#define UPPER_L1_INDEX 2
#define PTE_POINTER(pa) (((pa) >> 2) | 1ul)
#define PTE_LEAF(pa) (((pa) >> 2) | 0xCFul) /* V R W X A D */

#define MPRV_S 0x20800ul /* MPRV with MPP=S */
#define S_MPP (1ul << 11)
#define VS_INITIAL (1ul << 9)
#define VECTOR_ASM ".option push\n.option arch, +v\n"

static volatile unsigned long cause, epc, tval, faults, trap_vstart;

static void __attribute__((used, noreturn)) unexpected_trap(void)
{
    uart_printf("Unexpected trap cause=%lu epc=%lx tval=%lx\n<<FAIL>>\n", cause, epc, tval);
    for (;;) {
    }
}

/* Return to the M-mode continuation of the active probe. */
__attribute__((naked, aligned(4))) static void fault_entry(void)
{
    __asm__ volatile("li t0, 0x20000\n csrc mstatus, t0\n"
                     "csrr t0, mcause\n la t1, cause\n sd t0, 0(t1)\n"
                     "csrr t0, mepc\n la t1, epc\n sd t0, 0(t1)\n"
                     "csrr t0, mtval\n la t1, tval\n sd t0, 0(t1)\n"
                     "la t1, faults\n ld t0, 0(t1)\n addi t0, t0, 1\n sd t0, 0(t1)\n"
                     "csrr t0, mstatus\n andi t0, t0, 0x600\n beqz t0, 1f\n"
                     "csrr t0, vstart\n la t1, trap_vstart\n sd t0, 0(t1)\n"
                     "csrw vstart, zero\n"
                     "1: csrrw t0, mscratch, zero\n beqz t0, unexpected_trap\n"
                     "csrw mepc, t0\n"
                     "li t0, 0x1800\n csrs mstatus, t0\n mret\n");
}

/* Only the probe instruction accesses data with MPRV. */
#define PROBE(instruction, address, access_mode, probe_pc, probe_value)                            \
    do {                                                                                           \
        faults = 0;                                                                                \
        __asm__ volatile("la t0, 1f\n csrw mscratch, t0\n"                                         \
                         "li t0, 0x1800\n csrc mstatus, t0\n csrs mstatus, %[mode]\n"              \
                         "la %[pc], 2f\n 2: " instruction "\n"                                     \
                         "li t0, 0x20000\n csrc mstatus, t0\n csrw mscratch, zero\n 1:\n"          \
                         : [pc] "=&r"(probe_pc), [value] "+r"(probe_value)                         \
                         : [va] "r"(address), [mode] "r"(access_mode)                              \
                         : "t0", "t1", "memory");                                                  \
    } while (0)

static int expect(const char *name, int ok)
{
    uart_printf("[%s] %s\n", ok ? "PASS" : "FAIL", name);
    return ok;
}

static int expect_trap(const char *name,
                       unsigned long expected_cause,
                       unsigned long expected_epc,
                       unsigned long expected_tval)
{
    uart_printf("%s cause=%lu epc=%lx tval=%lx traps=%lu\n", name, cause, epc, tval, faults);
    return expect(name,
                  faults == 1 && cause == expected_cause && epc == expected_epc &&
                      tval == expected_tval);
}

static uint32_t read_errors(void)
{
    return memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS);
}

static void use_root(unsigned long root)
{
    __asm__ volatile("fence rw, rw" ::: "memory");
    csr_write(satp, (8ul << 60) | (root >> 12));
    __asm__ volatile("sfence.vma" ::: "memory");
}

static void set_pte(unsigned long table, unsigned int index, unsigned long pte)
{
    ((volatile unsigned long *) table)[index] = pte;
}

static void install_good_mapping(void)
{
    set_pte(ROOT, 0, PTE_POINTER(LEVEL1));
    set_pte(LEVEL1, LOWER_L1_INDEX, PTE_POINTER(LOWER_TABLE));
    set_pte(LEVEL1, UPPER_L1_INDEX, PTE_POINTER(UPPER_TABLE));
    set_pte(LOWER_TABLE, 511, PTE_LEAF(LOWER_FRAME));
    set_pte(UPPER_TABLE, 0, PTE_LEAF(UPPER_FRAME));
}

/* Write a valid PTE without reading the line, then force the walker to DDR. */
static void seed_error_pte(unsigned int index, unsigned long pte)
{
    __asm__ volatile(".insn i 0x0f, 2, zero, %0, 4" : : "r"(ERROR_TABLE) : "memory"); /* cbo.zero */
    set_pte(ERROR_TABLE, index, pte);
    __asm__ volatile("fence rw, rw\n .insn i 0x0f, 2, zero, %0, 2\n fence rw, rw"
                     :
                     : "r"(ERROR_TABLE)
                     : "memory"); /* cbo.flush */
}

static unsigned long run_s_fetch(unsigned long pc)
{
    register unsigned long marker __asm__("a0") = 0;
    faults = 0;
    __asm__ volatile("la t0, 1f\n csrw mscratch, t0\n"
                     "li t0, 0x1800\n csrc mstatus, t0\n csrs mstatus, %[s_mpp]\n"
                     "csrw mepc, %[pc]\n mret\n 1:\n"
                     : "+r"(marker)
                     : [pc] "r"(pc), [s_mpp] "r"(S_MPP)
                     : "t0", "t1", "memory");
    return marker;
}

/* addi a0, zero, 0x53 followed by ecall to bounce back to M. */
static void write_fetch_stub(unsigned long address)
{
    volatile uint16_t *code = (volatile uint16_t *) address;
    code[0] = 0x0513;
    code[1] = 0x0530;
    code[2] = 0x0073;
    code[3] = 0x0000;
}

static int check_fetch(const char *name, unsigned long pc, unsigned long fault_va)
{
    uint32_t before = read_errors();
    unsigned long marker = run_s_fetch(pc);
    int ok = expect_trap(name, EXC_INSN_ACCESS, pc, fault_va);
    ok &=
        expect("failed PTE read and untouched fetch marker", read_errors() > before && marker == 0);

    install_good_mapping();
    use_root(ROOT);
    before = read_errors();
    marker = run_s_fetch(pc);
    ok &= expect_trap("repaired fetch ecall", EXC_ECALL_S, pc + 4, 0);
    ok &= expect("repaired fetch ran the stub", marker == 0x53 && read_errors() == before);
    return ok;
}

static int fetch_walk(void)
{
    const unsigned long direct_pc = UPPER_VA + 24;
    write_fetch_stub(UPPER_FRAME + 24);
    write_fetch_stub(LOWER_FRAME + PAGE_BYTES - 2);
    __asm__ volatile("fence.i" ::: "memory");
    install_good_mapping();

    seed_error_pte(0, PTE_POINTER(LEVEL1));
    use_root(ERROR_TABLE);
    int ok = check_fetch("fetch level-2 PTE read", direct_pc, direct_pc);

    seed_error_pte(UPPER_L1_INDEX, PTE_POINTER(UPPER_TABLE));
    set_pte(ROOT, 0, PTE_POINTER(ERROR_TABLE));
    use_root(ROOT);
    ok &= check_fetch("fetch level-1 PTE read", direct_pc, direct_pc);

    seed_error_pte(0, PTE_LEAF(UPPER_FRAME));
    set_pte(LEVEL1, UPPER_L1_INDEX, PTE_POINTER(ERROR_TABLE));
    use_root(ROOT);
    ok &= check_fetch("fetch level-0 PTE read", direct_pc, direct_pc);

    set_pte(LEVEL1, UPPER_L1_INDEX, PTE_POINTER(ERROR_TABLE));
    use_root(ROOT);
    ok &= check_fetch("straddling fetch PTE read", UPPER_VA - 2, UPPER_VA);
    return ok;
}

static volatile uint32_t *const lower_bytes = (volatile uint32_t *) (UPPER_FRAME - 4);
static volatile uint32_t *const upper_bytes = (volatile uint32_t *) UPPER_FRAME;
#define LOWER_WORD 0x04030201u
#define UPPER_WORD 0x08070605u
#define SPLIT_ADDRESS (UPPER_VA - 4)

static void setup_split_walk(void)
{
    *lower_bytes = LOWER_WORD;
    *upper_bytes = UPPER_WORD;
    install_good_mapping();
    seed_error_pte(0, PTE_LEAF(UPPER_FRAME));
    set_pte(LEVEL1, UPPER_L1_INDEX, PTE_POINTER(ERROR_TABLE));
    use_root(ROOT);
}

static int misaligned_walk(void)
{
    setup_split_walk();
    unsigned long pc, value = 0xDEADBEEF5A5AA5A5ul;
    uint32_t before = read_errors();
    PROBE("sd %[value], 0(%[va])", SPLIT_ADDRESS, MPRV_S, pc, value);
    int ok = expect_trap("misaligned store upper PTE read", EXC_STORE_ACCESS, pc, UPPER_VA);
    ok &= expect("store walk reached DDR", read_errors() > before);
    ok &= expect("faulting store preserved both halves",
                 *lower_bytes == LOWER_WORD && *upper_bytes == UPPER_WORD);

    use_root(ROOT);
    value = ~0ul;
    before = read_errors();
    PROBE("ld %[value], 0(%[va])", SPLIT_ADDRESS, MPRV_S, pc, value);
    ok &= expect_trap("misaligned load upper PTE read", EXC_LOAD_ACCESS, pc, UPPER_VA);
    ok &= expect("load walk reached DDR and left its destination alone",
                 read_errors() > before && value == ~0ul);

    set_pte(LEVEL1, UPPER_L1_INDEX, PTE_POINTER(UPPER_TABLE));
    use_root(ROOT);
    PROBE("ld %[value], 0(%[va])", SPLIT_ADDRESS, MPRV_S, pc, value);
    ok &= expect("repaired split load",
                 faults == 0 && value == ((uint64_t) UPPER_WORD << 32 | LOWER_WORD));
    return ok;
}

static unsigned long setup_vector_load(void)
{
    unsigned long vl;
    __asm__ volatile(VECTOR_ASM "vsetvli %0, %1, e8, m1, tu, mu\n vmv.v.i v8, -1\n.option pop"
                     : "=r"(vl)
                     : "r"(8ul)
                     : "memory");
    return vl;
}

static int vector_prefix_matches(void)
{
    uint8_t bytes[4] = {0};
    __asm__ volatile(VECTOR_ASM "vsetvli zero, %0, e8, m1, tu, mu\n vse8.v v8, (%1)\n.option pop"
                     :
                     : "r"(4ul), "r"(bytes)
                     : "memory");
    return bytes[0] == 1 && bytes[1] == 2 && bytes[2] == 3 && bytes[3] == 4;
}

static int vector_walk(void)
{
    setup_split_walk();
    csr_set(mstatus, VS_INITIAL);
    int ok = expect("configured eight byte elements", setup_vector_load() == 8);
    unsigned long pc, vl = ~0ul;
    uint32_t before = read_errors();
    trap_vstart = ~0ul;
    PROBE(VECTOR_ASM "vle8.v v8, (%[va])\n csrr %[value], vl\n.option pop",
          SPLIT_ADDRESS,
          MPRV_S,
          pc,
          vl);
    ok &= expect_trap("vle8.v upper PTE read", EXC_LOAD_ACCESS, pc, UPPER_VA);
    uart_printf("vle8.v trap vstart=%lu\n", trap_vstart);
    ok &= expect("vle8.v reported element four in vstart", trap_vstart == 4);
    ok &= expect("vle8.v walk reached DDR and loaded four bytes",
                 read_errors() > before && vector_prefix_matches());

    use_root(ROOT);
    ok &= expect("reconfigured eight byte elements", setup_vector_load() == 8);
    before = read_errors();
    PROBE(VECTOR_ASM "vle8ff.v v8, (%[va])\n csrr %[value], vl\n.option pop",
          SPLIT_ADDRESS,
          MPRV_S,
          pc,
          vl);
    uart_printf("vle8ff.v vl=%lu traps=%lu\n", vl, faults);
    ok &= expect("vle8ff.v trimmed vl and cleared vstart without trapping",
                 faults == 0 && vl == 4 && csr_read(vstart) == 0);
    ok &= expect("vle8ff.v walk reached DDR and loaded four bytes",
                 read_errors() > before && vector_prefix_matches());
    return ok;
}

#define STREAM_BASE 0x83000000ul
#define STREAM_LINES 16
#define PREFETCH_ERROR_LINE (STREAM_BASE + 21 * 64) /* +axi_rd_error_addr=3000540 */

static int prefetch_counters(void)
{
    int ok = expect("read-error registers reset",
                    read_errors() == 0 &&
                        !(memory_error_read32(MEMORY_ERROR_STATUS) & MEMORY_ERROR_AXI_RD));

    /* Train L2 with one load from the lower sector of each line. Use the
     * preceding load's data to choose an aligned dword within that sector,
     * so the requests reach L2 in order. The error line is six lines beyond
     * the last load, within the L2 lookahead.
     */
    __asm__ volatile("mv t0, %0\n .set .Lstream_offset, 0\n .rept %c1\n"
                     "ld t0, .Lstream_offset(t0)\n andi t0, t0, 24\n add t0, %0, t0\n"
                     ".set .Lstream_offset, .Lstream_offset + 64\n .endr\n"
                     :
                     : "r"(STREAM_BASE), "i"(STREAM_LINES)
                     : "t0", "memory");

    uint32_t prefetch_errors = 0;
    for (unsigned int poll = 0; poll < 512 && prefetch_errors == 0; poll++)
        prefetch_errors = read_errors();
    uint32_t status = memory_error_read32(MEMORY_ERROR_STATUS);
    uart_printf(
        "After prefetch read errors=%u status=%x traps=%lu\n", prefetch_errors, status, faults);
    ok &= expect("prefetch error counted without a trap",
                 prefetch_errors > 0 && (status & MEMORY_ERROR_AXI_RD) && faults == 0);

    /* With no observed error, even a speculative demand uses another page. */
    unsigned long demand_va;
    __asm__ volatile("seqz %0, %1\n slli %0, %0, 12\n add %0, %0, %2"
                     : "=&r"(demand_va)
                     : "r"(prefetch_errors), "r"(PREFETCH_ERROR_LINE));
    unsigned long pc, value = ~0ul;
    PROBE("ld %[value], 0(%[va])", demand_va, 0ul, pc, value);
    ok &= expect_trap(
        "demand read of failed prefetch line", EXC_LOAD_ACCESS, pc, PREFETCH_ERROR_LINE);
    uint32_t demand_errors = read_errors();
    uart_printf("After demand read errors=%u\n", demand_errors);
    ok &= expect("demand retried DDR and discarded the failed data",
                 demand_errors > prefetch_errors && value == ~0ul);
    return ok;
}

int main(void)
{
    csr_write(mscratch, 0);
    csr_write(mie, 0);
    csr_write(medeleg, 0);
    set_trap_handler(fault_entry);

    int ok = 0;
    switch (BUS_ERROR_CASE) {
        case FETCH_WALK:
            ok = fetch_walk();
            break;
        case MISALIGNED_WALK:
            ok = misaligned_walk();
            break;
        case VECTOR_WALK:
            ok = vector_walk();
            break;
        case PREFETCH_COUNTERS:
            ok = prefetch_counters();
            break;
    }
    csr_write(satp, 0);
    uart_puts(ok ? "<<PASS>>\n" : "<<FAIL>>\n");
    return 0;
}
