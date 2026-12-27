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
 * Machine-timer interrupts swept one cycle at a time across a crypto
 * instruction: its service at the ROB head and its execution in the vector
 * engine after it retires. mtime counts core cycles. For each case, an
 * uninterrupted run measures the engine's execution span after setup loads
 * drain, a bracket-and-binary search locates the timer offset where mepc
 * crosses the crypto instruction, and a one-cycle sweep covers from shortly
 * before that crossing to past the end of execution, with bounded narrow
 * retries if memory jitter skips a window.
 *
 * The handler records mepc, vl, vtype and vstart, saves v8-v9 and v16-v17
 * with whole-register stores, changes vl and vtype, overwrites the registers,
 * restores them and returns. A whole-register store waits for the engine, so
 * the saved image must be the instruction's sources when mepc is at or before
 * it and its complete result when mepc is after it, never a mixture. After
 * each interrupt the destination, the key, vl, vtype and vstart must equal an
 * uninterrupted run's. Check that run against the round-key XOR or a
 * known answer, including the undisturbed words beyond vl.
 *
 * Cases: vaesz.vs on two element groups (the result is checked against the
 * round-key XOR as well), the same after csrw vstart, 4 (the interrupt may
 * arrive between the two), and vclmul.vv on four elements, which runs one
 * element at a time. The three SHA-512 forms use e64/m2 and vl=4, crossing
 * two registers at VLEN 128. The separate ARCH_VLEN builds use the minimum
 * LMUL that fits the group (m1 at 256 and 512, m2 at 128) and export a signature.
 * Younger ECALLs and an immediate scalar read of v17 (v16 for m1) follow
 * each SHA-512 form. The three SHA-256 forms use e32/m2 and vl=4,
 * followed by a younger ECALL or an immediate scalar read of v16. An older
 * WFI also gates an ECALL behind each SHA form until both are in the ROB;
 * the bench wakes WFI with a globally masked software interrupt. The
 * simulation monitor requires interrupts between both SHA-512 beats and an
 * interrupt, exception and flush during every SHA form at both widths.
 */
#include "../vec_common/vec_test.h"
#include "mmio.h"

#ifndef CRYPTO_IRQ_GATES_ONLY
#define CRYPTO_IRQ_GATES_ONLY 0
#endif

#ifndef CRYPTO_IRQ_CASE_MASK
#define CRYPTO_IRQ_CASE_MASK 0x1ffu
#endif

/* Two-register images in the cached DDR scratch region. */
#define IMAGES_BASE 0x83008400ul
#define IMG_STATE (IMAGES_BASE + 0x000ul) /* v16-v17 */
#define IMG_KEY (IMAGES_BASE + 0x080ul)   /* v8-v9 */
#define IMG_V24 (IMAGES_BASE + 0x100ul)   /* v24-v25 */
#define IMG_RESULT (IMAGES_BASE + 0x180ul)
#define IMG_REFERENCE (IMAGES_BASE + 0x200ul)
#define IMG_SNAP (IMAGES_BASE + 0x280ul) /* the handler's copy of v16-v17 */
#define IMG_SAVE8 (IMAGES_BASE + 0x300ul)
#define IMG_KEY_AFTER (IMAGES_BASE + 0x380ul)
#define S_(x) #x
#define S(x) S_(x)
#define IMG(addr) ((volatile uint64_t *) (addr))

__attribute__((used)) volatile uint64_t g_irq, g_exceptions, g_mcause, g_mepc, g_vl, g_vtype,
    g_vstart;
__attribute__((used)) static uint64_t irq_save[5];

/* mscratch holds irq_save. The handler preserves t0-t3 and t6 and the vector
 * state it changes. */
__asm__(
    ".pushsection .text.vec_irq,\"ax\"\n"
    ".balign 4\n"
    "irq_entry:\n"
    "  csrrw t6, mscratch, t6\n"
    "  sd t0, 0(t6)\n"
    "  sd t1, 8(t6)\n"
    "  sd t2, 16(t6)\n"
    "  sd t3, 24(t6)\n"
    "  csrr t0, mcause\n"
    "  la t1, g_mcause\n"
    "  sd t0, 0(t1)\n"
    "  csrr t2, mepc\n"
    "  la t1, g_mepc\n"
    "  sd t2, 0(t1)\n"
    "  bgez t0, 3f\n"
    "  li t0, 0x4000001c\n" /* mtimecmp[63:32] = ~0: disarm */
    "  li t1, -1\n"
    "  sw t1, 0(t0)\n"
    "  la t1, g_irq\n"
    "  j 5f\n"
    "3:\n"
    "  addi t2, t2, 4\n" /* Skip the faulting instruction. */
    "  csrw mepc, t2\n"
    "  la t1, g_exceptions\n"
    "5:\n"
    "  ld t0, 0(t1)\n"
    "  addi t0, t0, 1\n"
    "  sd t0, 0(t1)\n"
    "  csrr t2, vl\n"
    "  csrr t3, vtype\n"
    "  la t1, g_vl\n"
    "  sd t2, 0(t1)\n"
    "  la t1, g_vtype\n"
    "  sd t3, 0(t1)\n"
    "  csrr t0, vstart\n"
    "  la t1, g_vstart\n"
    "  sd t0, 0(t1)\n"
    "  sd t0, 32(t6)\n"
    "  csrw vstart, zero\n"
    "  li t1, " S(
        IMG_SNAP) "\n"
                  "  .insn r 0x27, 0, 0x11, x16, t1, x8\n" /* vs2r.v v16 */
                  "  li t1, " S(
                      IMG_SAVE8) "\n"
                                 "  .insn r 0x27, 0, 0x11, x8, t1, x8\n" /* vs2r.v v8 */
                                 "  .insn i 0x57, 7, t0, x0, 1\n" /* vsetvli t0, x0, e8, m2 */
                                 "  .word 0x5e0fb857\n"           /* vmv.v.i v16, -1 */
                                 "  .word 0x5e003457\n"           /* vmv.v.i v8, 0 */
                                 "  li t1, " S(
                                     IMG_SNAP) "\n"
                                               "  .insn r 0x07, 0, 0x11, x16, t1, x8\n" /* vl2re8.v
                                                                                           v16 */
                                               "  li t1, " S(
                                                   IMG_SAVE8) "\n"
                                                              "  .insn r 0x07, 0, 0x11, x8, t1, "
                                                              "x8\n" /* vl2re8.v v8 */
                                                              "  .insn r 0x57, 7, 0x40, x0, t2, "
                                                              "t3\n" /* vsetvl x0, t2, t3 */
                                                              "  ld t0, 32(t6)\n"
                                                              "  csrw vstart, t0\n"
                                                              "  ld t0, 0(t6)\n"
                                                              "  ld t1, 8(t6)\n"
                                                              "  ld t2, 16(t6)\n"
                                                              "  ld t3, 24(t6)\n"
                                                              "  csrrw t6, mscratch, t6\n"
                                                              "  mret\n"
                                                              ".popsection\n");
extern char irq_entry[];

#define OPV(f, m, a, b, t, d)                                                                      \
    (((uint32_t) (f) << 26) | ((m) << 25) | ((a) << 20) | ((b) << 15) | ((t) << 12) | ((d) << 7) | \
     0x57)
#define VAESZ_VS (OPV(0x29, 1, 8, 7, 2, 16) | 0x20u) /* vaesz.vs v16, v8 */
#define VCLMUL_VV OPV(0x0c, 1, 8, 24, 2, 16)         /* vclmul.vv v16, v8, v24 */
#define VSHA2(f) (OPV(f, 1, 8, 24, 2, 16) | 0x20u)
#if defined(ARCH_VLEN) && ARCH_VLEN >= 256
#define SHA_LMUL VT_M1
#else
#define SHA_LMUL VT_M2
#endif

static unsigned long setvl(unsigned long avl, unsigned long vt)
{
    unsigned long vl;
    __asm__ volatile(".insn r 0x57, 7, 0x40, %0, %1, %2" : "=r"(vl) : "r"(avl), "r"(vt) : "memory");
    return vl;
}

static void load_registers(void)
{
    __asm__ volatile(".insn r 0x07, 0, 0x11, x8, %0, x8" ::"r"(IMG_KEY) : "memory");
    __asm__ volatile(".insn r 0x07, 0, 0x11, x16, %0, x8" ::"r"(IMG_STATE) : "memory");
    __asm__ volatile(".insn r 0x07, 0, 0x11, x24, %0, x8" ::"r"(IMG_V24) : "memory");
}

static void store_registers(unsigned long result)
{
    __asm__ volatile(".insn r 0x27, 0, 0x11, x16, %0, x8" ::"r"(result) : "memory");
    __asm__ volatile(".insn r 0x27, 0, 0x11, x8, %0, x8" ::"r"(IMG_KEY_AFTER) : "memory");
}

struct marks {
    unsigned long csrw, crypto;
};

/* Sets mstatus bits `mie`, runs the case's instruction and waits up to
 * `spins` polls for the interrupt, all in one block, so mepc orders against
 * the instruction by address. marks receives the addresses. */
#define WINDOW(prefix, word)                                                                       \
    __asm__ volatile("lla %0, 1f\n"                                                                \
                     "lla %1, 2f\n"                                                                \
                     "csrs mstatus, %4\n"                                                          \
                     "1: " prefix "\n"                                                             \
                     "2: .word %6\n"                                                               \
                     "3: ld %3, 0(%5)\n"                                                           \
                     "bnez %3, 4f\n"                                                               \
                     "addi %2, %2, -1\n"                                                           \
                     "bnez %2, 3b\n"                                                               \
                     "4: csrc mstatus, %4\n"                                                       \
                     : "=&r"(a), "=&r"(b), "+r"(spins), "=&r"(t)                                   \
                     : "r"(mie), "r"(&g_irq), "i"(word), "r"(4ul)                                  \
                     : "memory")

static void operation(unsigned c, unsigned long mie, unsigned long spins, struct marks *m)
{
    unsigned long a, b, t;
    switch (c) {
        case 0:
            WINDOW("nop", VAESZ_VS);
            break;
        case 1:
            WINDOW("csrw vstart, %7", VAESZ_VS);
            break;
        case 2:
            WINDOW("nop", VCLMUL_VV);
            break;
        case 3:
        case 6:
            WINDOW("nop", VSHA2(0x2d));
            break;
        case 4:
        case 7:
            WINDOW("nop", VSHA2(0x2e));
            break;
        default:
            WINDOW("nop", VSHA2(0x2f));
            break;
    }
    m->csrw = c == 1 ? a : 0;
    m->crypto = b;
}

static unsigned g_words;

#include "arch.h"

/* The dependent scalar read has no intervening vector CSR drain. */
#define READ_AFTER(word, reg)                                                                      \
    __asm__ volatile(".word %1\n.insn r 0x57, 2, 0x21, %0, x0, " #reg                              \
                     : "=r"(value)                                                                 \
                     : "i"(word)                                                                   \
                     : "memory")

/* Vary the younger exception's distance from the committed crypto op. */
#define FAULT_AFTER(word)                                                                          \
    __asm__ volatile("lla %0, 2f\n.word %2\n"                                                      \
                     "1: addi %1, %1, -1\nbnez %1, 1b\n2: ecall"                                   \
                     : "=&r"(pc), "+r"(delay)                                                      \
                     : "i"(word)                                                                   \
                     : "memory")

#define FAULT_NOW(word)                                                                            \
    __asm__ volatile("lla %0, 1f\n.word %1\n1: ecall" : "=&r"(pc) : "i"(word) : "memory")

/* WFI holds retirement until the bench has observed the younger ECALL's
 * completion in the ROB. FENCE drains older stores before WFI; crypto
 * itself completes its operand/legality work
 * at the head. Four ready NOPs put acceptance inside the executor
 * after waking WFI, independently of instruction fetch latency. */
#define FAULT_GATED(name, word)                                                                    \
    __asm__ volatile(".option push\n.option norvc\nfence rw, rw\n"                                 \
                     "lla %0, 2f\n"                                                                \
                     "crypto_ecall_" #name ": wfi\n"                                               \
                     ".word %1\n.rept 4\nnop\n.endr\n2: ecall\n"                                   \
                     ".option pop\n"                                                               \
                     : "=&r"(pc)                                                                   \
                     : "i"(word)                                                                   \
                     : "memory")

static uint64_t rdmtime(void);
static void arm(uint64_t when);

__attribute__((noinline, used)) static unsigned long gated_fault(unsigned c)
{
    unsigned long pc;
    /* Allow standalone execution; the bench requires an earlier software wake. */
    arm(rdmtime() + 1000000);
    __asm__ volatile("csrc mstatus, %0\ncsrs mie, %1" ::"r"(8ul), "r"(1ul << 3) : "memory");
    switch (c % 3) {
        case 0:
            FAULT_GATED(ms, VSHA2(0x2d));
            break;
        case 1:
            FAULT_GATED(ch, VSHA2(0x2e));
            break;
        default:
            FAULT_GATED(cl, VSHA2(0x2f));
            break;
    }
    __asm__ volatile("csrc mie, %0" ::"r"(1ul << 3) : "memory");
    MTIMECMP_HI = ~0u;
    return pc;
}

#define READ_SHA(word)                                                                             \
    do {                                                                                           \
        if (c >= 6 || SHA_LMUL == VT_M1)                                                           \
            READ_AFTER(word, x16);                                                                 \
        else                                                                                       \
            READ_AFTER(word, x17);                                                                 \
    } while (0)

#define FAULT_SHA(word)                                                                            \
    do {                                                                                           \
        if (distance)                                                                              \
            FAULT_AFTER(word);                                                                     \
        else                                                                                       \
            FAULT_NOW(word);                                                                       \
    } while (0)

static void check_younger(unsigned long pc, uint64_t before, unsigned long vt)
{
    store_registers(IMG_RESULT);
    VT_EQ(g_exceptions, before + 1, "one younger exception");
    VT_EQ(g_mcause, 11, "machine ECALL");
    VT_EQ(g_mepc, pc, "younger exception PC");
    VT_EQ(g_vstart, 0, "exception handler vstart");
    VT_EQ(g_vl, 4, "exception handler vl");
    VT_EQ(g_vtype, vt_expected_vtype(vt), "exception handler vtype");
    for (unsigned w = 0; w < g_words; w++) {
        VT_EQ(IMG(IMG_SNAP)[w], IMG(IMG_REFERENCE)[w], "exception snapshot");
        VT_EQ(IMG(IMG_RESULT)[w], IMG(IMG_REFERENCE)[w], "exception result");
        VT_EQ(IMG(IMG_KEY_AFTER)[w], IMG(IMG_KEY)[w], "exception source");
    }
}

static void probe_younger_sweep(unsigned c, unsigned long vt)
{
    unsigned long value;
    load_registers();
    setvl(4, vt);
    switch (c % 3) {
        case 0:
            READ_SHA(VSHA2(0x2d));
            break;
        case 1:
            READ_SHA(VSHA2(0x2e));
            break;
        default:
            READ_SHA(VSHA2(0x2f));
            break;
    }
    uint64_t expected = c >= 6 ? (uint64_t) (int64_t) (int32_t) IMG(IMG_REFERENCE)[0]
                               : IMG(IMG_REFERENCE)[SHA_LMUL == VT_M1 ? 0 : g_words / 2];
    VT_EQ(value, expected, "immediate scalar read of crypto result");
    for (unsigned distance = 0; distance <= 24; distance++) {
        load_registers();
        setvl(4, vt);
        (void) VT_CSR_READ(vl);
        unsigned long pc, delay = distance;
        uint64_t before = g_exceptions;
        switch (c % 3) {
            case 0:
                FAULT_SHA(VSHA2(0x2d));
                break;
            case 1:
                FAULT_SHA(VSHA2(0x2e));
                break;
            default:
                FAULT_SHA(VSHA2(0x2f));
                break;
        }
        check_younger(pc, before, vt);
    }
}

static void probe_younger(unsigned c, unsigned long vt)
{
    if (!CRYPTO_IRQ_GATES_ONLY)
        probe_younger_sweep(c, vt);
    load_registers();
    setvl(4, vt);
    (void) VT_CSR_READ(vl);
    uint64_t before = g_exceptions;
    unsigned long pc = gated_fault(c);
    check_younger(pc, before, vt);
}

static uint64_t rdmtime(void)
{
    uint32_t hi, lo;
    do {
        hi = MTIME_HI;
        lo = MTIME_LO;
    } while (hi != MTIME_HI);
    return ((uint64_t) hi << 32) | lo;
}

static void arm(uint64_t when)
{
    MTIMECMP_HI = ~0u;
    MTIMECMP_LO = (uint32_t) when;
    MTIMECMP_HI = (uint32_t) (when >> 32);
}

static unsigned g_before, g_at, g_after;

static uint32_t element32(volatile uint64_t *regs, unsigned e)
{
    return (uint32_t) (regs[e / 2] >> (32 * (e & 1)));
}

enum {
    WIN_BEFORE = -1,
    WIN_AT = 0,
    WIN_AFTER = 1,
    K_SEARCH_START = 64,
    K_SEARCH_MAX = 4096,
    SWEEP_PAD_BEFORE = 12,
    SWEEP_PAD_AFTER = 16,
    MAX_WINDOW_RETRIES = 8,
};

struct window_counts {
    unsigned before, at, after;
};

static int probe_irq(unsigned c,
                     unsigned long avl,
                     unsigned long vt,
                     unsigned long vl,
                     uint64_t k,
                     struct marks *m,
                     struct window_counts *counts)
{
    g_irq = 0;
    g_mepc = 0;
    g_vstart = ~0ul;
    load_registers();
    setvl(avl, vt);
    /* Drain load_registers() before reading mtime so the timer window is not
     * shifted by cached-memory latency from setup. */
    (void) VT_CSR_READ(vl);
    arm(rdmtime() + k);
    operation(c, 8, 8192, m);
    MTIMECMP_HI = ~0u;
    store_registers(IMG_RESULT);
    VT_EQ(g_irq, 1, "one interrupt per arming");
    VT_EQ(g_mcause, 0x8000000000000007ull, "machine timer interrupt");
    VT_EQ(VT_CSR_READ(vl), vl, "vl after the interrupt");
    VT_EQ(VT_CSR_READ(vtype), vt_expected_vtype(vt), "vtype after the interrupt");
    VT_EQ(VT_CSR_READ(vstart), 0, "vstart after the instruction");
    VT_EQ(g_vl, vl, "vl seen by the handler");
    VT_EQ(g_vtype, vt_expected_vtype(vt), "vtype seen by the handler");
    int executed = g_mepc > m->crypto;
    int restarting = m->csrw != 0 && g_mepc > m->csrw && g_mepc <= m->crypto;
    VT_EQ(g_vstart, restarting ? 4 : 0, "vstart seen by the handler");
    int pos = executed ? WIN_AFTER : (g_mepc == m->crypto ? WIN_AT : WIN_BEFORE);
    counts->before += pos == WIN_BEFORE;
    counts->at += pos == WIN_AT;
    counts->after += pos == WIN_AFTER;
    unsigned bad_snap = 0, bad_result = 0, bad_key = 0;
    for (unsigned w = 0; w < g_words; w++) {
        uint64_t old = IMG(IMG_STATE)[w], done = IMG(IMG_REFERENCE)[w];
        bad_snap += IMG(IMG_SNAP)[w] != (executed ? done : old);
        bad_result += IMG(IMG_RESULT)[w] != done;
        bad_key += IMG(IMG_KEY_AFTER)[w] != IMG(IMG_KEY)[w];
    }
    VT_EQ(bad_snap, 0, "handler sees all of the instruction or none");
    VT_EQ(bad_result, 0, "interrupted result");
    VT_EQ(bad_key, 0, "interrupted key");
    if (bad_snap || bad_result) {
        vt_puts("  at k=");
        vt_dec(k);
        vt_puts(" mepc-crypto=");
        vt_dec(g_mepc - m->crypto);
        vt_puts("\r\n");
    }
    return pos;
}

/* Low carryless products of v8 and v24, then SHA-512 and SHA-256 MS, CH,
 * CL from test_vec_sha2_group.py's scalar model with (vd, vs2, vs1) =
 * (IMG_STATE, IMG_KEY, IMG_V24). Each active word differs from its input. */
static const uint64_t answers[][4] = {
    {0x7a350c2c546eab30ull, 0xfde96c4dc1f20dbcull, 0xadfd0b16fc6b1d1bull, 0x7b2ca7264e251142ull},
    {0xec969609d87dae84ull, 0x7af9074b5d18ec91ull, 0x8a41292f34650acaull, 0x0dc6b40ef7473953ull},
    {0x21bd8ca4bceec883ull, 0x0e017f01bbcfea6bull, 0x28869dcddbec3053ull, 0x3793c7d82bd54cafull},
    {0x12b58070a6f9fcdcull, 0xc035192a1c6d4e17ull, 0x197e9199c5f764acull, 0xb48005dd61f06ac1ull},
    {0x765a4b54672bb3dcull, 0x066bb37fd614eb80ull},
    {0x467c60cd4dff7256ull, 0x256fb89c07c9762cull},
    {0xd761e20e38dde6ccull, 0x961d36d3f2a7eaa2ull},
};

/* AES uses two e32 groups; multiply and both SHA widths use four elements. */
static void run_case(unsigned c)
{
    if (CRYPTO_IRQ_GATES_ONLY && c < 3)
        return;
    const unsigned long vt = c >= 2 && c < 6 ? VT_VTYPE(VT_E64, c == 2 ? VT_M2 : SHA_LMUL, 0)
                                             : VT_VTYPE(VT_E32, VT_M2, 0);
    const unsigned long avl = c >= 2 ? 4 : 8;
    const unsigned start = c == 1 ? 4 : 0;
    struct marks m;

    /* Warm code and data lines before measuring the uninterrupted engine span. */
    load_registers();
    unsigned long vl = setvl(avl, vt);
    VT_EQ(vl, avl, "case vl");
    operation(c, 0, 1, &m);
    (void) VT_CSR_READ(vl);

    /* Uninterrupted reference run. Wait for load_registers() before timing so
     * busy covers only the window and the vector engine's execution. */
    load_registers();
    setvl(avl, vt);
    (void) VT_CSR_READ(vl);
    uint64_t t0 = rdmtime();
    operation(c, 0, 1, &m);
    (void) VT_CSR_READ(vl);
    uint64_t t1 = rdmtime();
    store_registers(IMG_REFERENCE);
    const uint64_t busy = t1 - t0;
    VT_EQ(VT_CSR_READ(vstart), 0, "reference run clears vstart");
#ifdef ARCH_VLEN
    /* The timer and ECALL checks compare against this exact image. */
    VT_EQ(VT_CSR_READ(vtype), vt_expected_vtype(ARCH_E64), "SHA-512 reference vtype");
    VT_EQ(VT_CSR_READ(vl), 4, "SHA-512 reference vl");
    arch_record(IMG_REFERENCE);
#endif
    if (c < 2) {
        for (unsigned e = 0; e < g_words * 2; e++) {
            uint32_t initial = element32(IMG(IMG_STATE), e);
            uint32_t want =
                e >= start && e < vl ? initial ^ element32(IMG(IMG_KEY), e % 4) : initial;
            VT_EQ(element32(IMG(IMG_REFERENCE), e), want, "round-zero reference");
        }
    } else {
        unsigned active_words = c >= 6 ? 2 : 4;
        for (unsigned w = 0; w < g_words; w++) {
            uint64_t want = w < active_words ? answers[c - 2][w] : IMG(IMG_STATE)[w];
            VT_EQ(IMG(IMG_REFERENCE)[w], want, "crypto known answer");
        }
    }

    if (CRYPTO_IRQ_GATES_ONLY) {
        probe_younger(c, vt);
        return;
    }

    /* Locate the offset where mepc crosses the crypto instruction: probe k = 0
     * (before), bracket an offset after the instruction, then binary-search the
     * crossing. Every probe checks full architectural state. */
    struct window_counts counts = {0, 0, 0};
    uint64_t lo = 0;
    int p = probe_irq(c, avl, vt, vl, 0, &m, &counts);
    uint64_t hi = K_SEARCH_START;
    if (p != WIN_AFTER) {
        while (hi < K_SEARCH_MAX) {
            p = probe_irq(c, avl, vt, vl, hi, &m, &counts);
            if (p == WIN_AFTER)
                break;
            if (p == WIN_BEFORE) {
                lo = hi;
                hi *= 2;
            } else {
                hi += 32;
            }
        }
        if (p != WIN_AFTER) {
            hi = K_SEARCH_MAX;
            (void) probe_irq(c, avl, vt, vl, hi, &m, &counts);
        }
    } else {
        hi = 0;
    }

    uint64_t last_before = lo;
    uint64_t first_after = hi;
    while (hi > lo + 4) {
        uint64_t mid = lo + (hi - lo) / 2;
        p = probe_irq(c, avl, vt, vl, mid, &m, &counts);
        if (p == WIN_BEFORE) {
            lo = mid;
            if (mid > last_before)
                last_before = mid;
        } else {
            hi = mid;
            if (p == WIN_AFTER && mid < first_after)
                first_after = mid;
        }
    }

    /* Sweep one cycle at a time from shortly before the crossing through the
     * instruction's ROB-head service and its full execution in the engine. */
    const uint64_t sweep_lo = lo > SWEEP_PAD_BEFORE ? lo - SWEEP_PAD_BEFORE : 0;
    const uint64_t sweep_hi = hi + busy + SWEEP_PAD_AFTER;
    for (uint64_t k = sweep_lo; k <= sweep_hi; k++) {
        p = probe_irq(c, avl, vt, vl, k, &m, &counts);
        if (p == WIN_BEFORE && k > last_before)
            last_before = k;
        else if (p == WIN_AFTER && k < first_after)
            first_after = k;
    }

    /* Repeat the two-beat SHA-512 window in the opposite direction. Cached
     * code and predictor history can move the read gap past an ascending
     * probe even when both architectural sides of the instruction were hit.
     * Reversing the order supplies a second history at every nearby offset. */
    if (g_words == 4 && c >= 3 && c < 6) {
        const uint64_t edge_lo = last_before < first_after ? last_before : first_after;
        const uint64_t edge_hi = last_before < first_after ? first_after : last_before;
        const uint64_t reverse_lo = edge_lo > SWEEP_PAD_BEFORE ? edge_lo - SWEEP_PAD_BEFORE : 0;
        const uint64_t reverse_hi = edge_hi + busy + SWEEP_PAD_AFTER;
        for (uint64_t k = reverse_hi;; k--) {
            (void) probe_irq(c, avl, vt, vl, k, &m, &counts);
            if (k == reverse_lo)
                break;
        }
    }

    /* Bounded retries around the observed crossing if memory jitter shifts a
     * narrow window out of the primary sweep. */
    for (unsigned retry = 0;
         retry < MAX_WINDOW_RETRIES && (counts.before == 0 || counts.at == 0 || counts.after == 0);
         retry++) {
        if (counts.before == 0) {
            (void) probe_irq(c, avl, vt, vl, 0, &m, &counts);
        }
        if (counts.after == 0) {
            uint64_t far_k = sweep_hi + (16ull << retry);
            if (far_k > K_SEARCH_MAX)
                far_k = K_SEARCH_MAX;
            p = probe_irq(c, avl, vt, vl, far_k, &m, &counts);
            if (p == WIN_AFTER && far_k < first_after)
                first_after = far_k;
        }
        if (counts.at == 0) {
            uint64_t a = last_before < first_after ? last_before : first_after;
            uint64_t b = last_before < first_after ? first_after : last_before;
            while (b > a + 8 && counts.at == 0) {
                uint64_t mid = a + (b - a) / 2;
                p = probe_irq(c, avl, vt, vl, mid, &m, &counts);
                if (p == WIN_BEFORE)
                    a = mid;
                else
                    b = mid;
            }
            uint64_t win_lo = a > 4 ? a - 4 : 0;
            uint64_t win_hi = b + 4;
            for (uint64_t k = win_lo; k <= win_hi && counts.at == 0; k++) {
                p = probe_irq(c, avl, vt, vl, k, &m, &counts);
                if (p == WIN_BEFORE)
                    last_before = k;
                else if (p == WIN_AFTER && k < first_after)
                    first_after = k;
            }
        }
    }

    VT_TRUE(counts.before != 0, "interrupts before the instruction");
    VT_TRUE(counts.at != 0, "interrupts at the instruction");
    VT_TRUE(counts.after != 0, "interrupts after the instruction");
    g_before += counts.before;
    g_at += counts.at;
    g_after += counts.after;
    if (c >= 3)
        probe_younger(c, vt);
}

int main(void)
{
    vt_enable_vector();
    g_words = (unsigned) (2 * vt_vlenb() / 8); /* 64-bit words in two registers */
    uint64_t seed = 0x9e3779b97f4a7c15ull;
    /* Fill all 16 words per image so the operands are independent of VLEN.
     * Keep this layout in sync with arch_signature.py. */
    for (unsigned w = 0; w < 3 * 16; w++)
        IMG(IMAGES_BASE)[w] = vt_rand(&seed);
#ifdef ARCH_VLEN
    if (g_words != ARCH_VLEN / 32) {
        VT_EQ(g_words, ARCH_VLEN / 32, "profile vector length");
        return vt_finish("vec_crypto_irq_test");
    }
    arch_cases();
#endif
    __asm__ volatile("csrw mscratch, %0" ::"r"(irq_save));
    __asm__ volatile("csrw mtvec, %0" ::"r"(irq_entry));
    MTIMECMP_HI = ~0u;
    __asm__ volatile("csrs mie, %0" ::"r"(1ul << 7));
    unsigned expected_exceptions = 0;
    for (unsigned c = 0; c < 9; c++) {
        if (!((CRYPTO_IRQ_CASE_MASK) & (1u << c)))
            continue;
        run_case(c);
        if (c >= 3)
            expected_exceptions += CRYPTO_IRQ_GATES_ONLY ? 1u : 26u;
    }
    __asm__ volatile("csrc mie, %0" ::"r"(1ul << 7));
    VT_EQ(g_exceptions, expected_exceptions, "only the expected younger exceptions");
#ifdef ARCH_VLEN
    VT_EQ(vec_arch_signature.bodies, ARCH_RECORDS, "all profile results recorded");
#endif
    vt_puts("interrupts before ");
    vt_dec(g_before);
    vt_puts(", at ");
    vt_dec(g_at);
    vt_puts(", after ");
    vt_dec(g_after);
    vt_puts("\r\n");
    return vt_finish("vec_crypto_irq_test");
}
