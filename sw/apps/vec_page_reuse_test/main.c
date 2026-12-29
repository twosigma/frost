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
 * Translated strided, indexed and segment vector loads and stores, whose
 * element runs can share page translations across instructions.
 *
 * The page-reuse cases run under MPRV with MPP = S on an Sv39 map and check each
 * loaded element and each stored byte through scalar accesses:
 *   1. One, two and three pages, a page per element, every index width, and
 *      a fifth fill with a held page, for loads and stores and two-field segments.
 *   2. A 2 MiB leaf: each 4 KiB page of it has its own frame.
 *   3. An invalid PTE made valid by a store, with no fence: the faulting
 *      element is retried from vstart and succeeds.
 *   4. A page whose PTE loses write permission between two stores (with a
 *      fence): the second store faults with nothing written.
 *   5. Elements alternating between a cached page and an Svpbmt NC page in low
 *      BRAM, which runs uncached.
 *   6. The canonical boundary: an element at 0x3f_ffff_fffc straddles into the
 *      noncanonical 0x40_0000_0000 and page-faults there, with xtval the page
 *      base, even after an element at the canonical 0xffff_ffc0_0000_0010 that
 *      has the same 27-bit page number; a noncanonical first page with that
 *      number page-faults too.
 * It then times warm same-page forms at e32, m1 and VLMAX, translated and bare,
 * five back-to-back instructions sharing a context. The real-program observer
 * checks the page walks and the complete set of 16 BENCH lines.
 * At VLEN 256 it also runs masked fault-only-first, strided, indexed, whole-
 * register and mask loads at the canonical boundary in S mode, with traps in M.
 */

#include "vec_test.h"

#define PT_ROOT 0x83410000ul
#define PT_L1 0x83411000ul
#define PT_L0 0x83412000ul
#define PT_L1_TOP 0x83413000ul /* VA 0x3f_c000_0000.. */
#define PT_L0_TOP 0x83414000ul
#define PT_L1_HIGH 0x83415000ul /* VA 0xffff_ffc0_0000_0000.. */
#define PT_L0_HIGH 0x83416000ul
#define FRAMES 0x83420000ul   /* nine 4 KiB frames */
#define SUPER_PA 0x83600000ul /* a 2 MiB-aligned frame for the superpage */
#define BRAM_PAGE_PA 0x00028000ul
#define VA_BASE 0x00400000ul
#define VA_SUPER 0x00800000ul
#define VA_TOP 0x3ffffff000ul
#define VA_BELOW_TOP (VA_TOP - 4096u)
#define VA_NONCANONICAL (VA_TOP + 4096u)
#define VA_EDGE_CODE (VA_TOP - 8192u)
#define VA_HIGH 0xffffffc000000000ul
#define PA_TOP (FRAMES + 6u * 4096u)
#define PA_BELOW_TOP (FRAMES + 8u * 4096u)

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_W (1ul << 2)
#define PTE_X (1ul << 3)
#define PTE_A (1ul << 6)
#define PTE_D (1ul << 7)
#define PTE_PBMT_NC (1ul << 61)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)
#define PTE_RW (PTE_V | PTE_R | PTE_W | PTE_A | PTE_D)
#define SATP_SV39 (8ul << 60)
#define MENVCFG_PBMTE (1ul << 62)

#define CAUSE_LOAD_PAGE 13ul
#define CAUSE_STORE_PAGE 15ul
#define CAUSE_S_ECALL 9ul

/* Page p of the map at VA_BASE + p * 4096: frames 0..5, page 6 unmapped at
 * first, page 7 the Svpbmt NC page in low BRAM. */
#define NC_PAGE 7u

static unsigned long g_vlmax; /* e32, m1 */

extern const char edge_ff[], edge_zero_stride[], edge_index[], edge_whole[], edge_mask[],
    edge_straddle[];

/* Map this 48-byte block into a single executable S-mode page. Each successful
 * load exits to M via ECALL, with a0 as the base and a1 as the stride. */
__asm__(".pushsection .text.edge_loads,\"ax\"\n"
        ".balign 64\n .option push\n .option norvc\n"
        "edge_ff: vle64ff.v v8, (a0), v0.t\n ecall\n"
        "edge_zero_stride: vlse32.v v8, (a0), zero\n ecall\n"
        "edge_index: vluxei64.v v8, (a0), v4\n ecall\n"
        "edge_whole: vl8re64.v v8, (a0)\n ecall\n"
        "edge_mask: vlm.v v8, (a0)\n ecall\n"
        "edge_straddle: vlse32.v v8, (a0), a1\n ecall\n"
        ".option pop\n .popsection\n");

static inline uint64_t rdcycle(void)
{
    uint64_t c;
    __asm__ volatile("csrr %0, cycle" : "=r"(c)::"memory");
    return c;
}

static uint8_t pat(unsigned long pa)
{
    return (uint8_t) ((pa * 0x9Du) ^ (pa >> 7) ^ 0x5Au);
}

/* Physical address of a data byte in the map. */
static unsigned long pa_of(unsigned long va)
{
    if (va >= VA_SUPER && va < VA_SUPER + (2ul << 20))
        return SUPER_PA + (va - VA_SUPER);
    if (va >= VA_TOP && va < VA_NONCANONICAL)
        return PA_TOP + (va - VA_TOP);
    if (va >= VA_BELOW_TOP && va < VA_TOP)
        return PA_BELOW_TOP + (va - VA_BELOW_TOP);
    if (va >= VA_HIGH && va < VA_HIGH + 4096u)
        return FRAMES + 7u * 4096u + (va - VA_HIGH);
    unsigned long page = (va - VA_BASE) >> 12;
    if (page == NC_PAGE)
        return BRAM_PAGE_PA + (va & 0xFFFu);
    return FRAMES + (va - VA_BASE);
}

static void fill(unsigned long pa, unsigned long len)
{
    for (unsigned long i = 0; i < len; i++)
        *(volatile uint8_t *) (pa + i) = pat(pa + i);
}

static void fill_all(void)
{
    fill(FRAMES, 8u * 4096u);
    fill(BRAM_PAGE_PA, 4096u);
    for (unsigned long p = 0; p < 4u; p++)
        fill(SUPER_PA + p * 4096u, 4096u);
    __asm__ volatile("fence rw, rw" ::: "memory");
}

static void sfence(void)
{
    __asm__ volatile("fence rw, rw\n sfence.vma" ::: "memory");
}

static void setup_sv39(void)
{
    volatile unsigned long *root = (volatile unsigned long *) PT_ROOT;
    volatile unsigned long *l1 = (volatile unsigned long *) PT_L1;
    volatile unsigned long *l0 = (volatile unsigned long *) PT_L0;
    volatile unsigned long *l1t = (volatile unsigned long *) PT_L1_TOP;
    volatile unsigned long *l0t = (volatile unsigned long *) PT_L0_TOP;
    volatile unsigned long *l1h = (volatile unsigned long *) PT_L1_HIGH;
    volatile unsigned long *l0h = (volatile unsigned long *) PT_L0_HIGH;
    for (int i = 0; i < 512; i++) {
        root[i] = 0;
        l1[i] = 0;
        l0[i] = 0;
        l1t[i] = 0;
        l0t[i] = 0;
        l1h[i] = 0;
        l0h[i] = 0;
    }
    root[0] = PTE_PPN(PT_L1) | PTE_V;
    l1[2] = PTE_PPN(PT_L0) | PTE_V;     /* VA_BASE */
    l1[4] = PTE_PPN(SUPER_PA) | PTE_RW; /* VA_SUPER: a 2 MiB leaf */
    for (unsigned long p = 0; p < 6u; p++)
        l0[p] = PTE_PPN(FRAMES + p * 4096u) | PTE_RW;
    l0[NC_PAGE] = PTE_PPN(BRAM_PAGE_PA) | PTE_PBMT_NC | PTE_RW;
    root[0xFF] = PTE_PPN(PT_L1_TOP) | PTE_V; /* VA_TOP */
    l1t[0x1FF] = PTE_PPN(PT_L0_TOP) | PTE_V;
    l0t[0x1FF] = PTE_PPN(PA_TOP) | PTE_RW;
    root[0x100] = PTE_PPN(PT_L1_HIGH) | PTE_V; /* VA_HIGH */
    l1h[0] = PTE_PPN(PT_L0_HIGH) | PTE_V;
    l0h[0] = PTE_PPN(FRAMES + 7u * 4096u) | PTE_RW;
    __asm__ volatile("csrs 0x30A, %0" : : "r"(MENVCFG_PBMTE));
    __asm__ volatile("fence rw, rw\n csrw satp, %0\n sfence.vma"
                     :
                     : "r"(SATP_SV39 | (PT_ROOT >> 12))
                     : "memory");
}

/* MPRV with MPP = S around one instruction; a trap resumes after it. */
#define MPRV_S_ON                                                                                  \
    "li t1, 0x1800\n csrc mstatus, t1\n li t1, 0x0800\n csrs mstatus, t1\n"                        \
    "li t1, 0x20000\n csrs mstatus, t1\n"
#define MPRV_OFF "li t1, 0x20000\n csrc mstatus, t1\n"

/* Register operands: %0 base, %1 stride or unused, v16.. indices, v8.. data. */
#define RUN_S(insn_asm, base, arg)                                                                 \
    __asm__ volatile(MPRV_S_ON insn_asm "\n" MPRV_OFF : : "r"(base), "r"(arg) : "t1", "memory")

/* Record the PC outside MPRV without changing the base/stride operands. */
#define FAULT_S(insn_asm, base, arg)                                                               \
    do {                                                                                           \
        unsigned long pc_;                                                                         \
        VT_EQ(vt_trap_count, 0, "setup before expected page fault");                               \
        vt_trap_clear();                                                                           \
        __asm__ volatile("lla t1, 1f\n sd t1, 0(%2)\n" MPRV_S_ON "1: " insn_asm "\n" MPRV_OFF      \
                         :                                                                         \
                         : "r"(base), "r"(arg), "r"(&pc_)                                          \
                         : "t1", "memory");                                                        \
        VT_EQ(vt_trap_count, 1, "one page fault");                                                 \
        VT_EQ(vt_trap_epc, pc_, "page fault pc");                                                  \
    } while (0)

#define VLSE32 ".insn r 0x07, 6, 0x05, x8, %0, %1"
#define VSSE32 ".insn r 0x27, 6, 0x05, x8, %0, %1"
/* vluxei<w>.v v8, (%0), v16 and vsuxei<w>.v */
#define VLUXEI(w) ".insn r 0x07, " #w ", 0x03, x8, %0, x16"
#define VSUXEI(w) ".insn r 0x27, " #w ", 0x03, x8, %0, x16"
#define VLSEG2E32 ".insn r 0x07, 6, 0x11, x8, %0, x0"
#define VSSEG2E32 ".insn r 0x27, 6, 0x11, x8, %0, x0"

static void vset_e32(unsigned long vl)
{
    unsigned long got;
    __asm__ volatile("vsetvli %0, %1, e32, m1, tu, mu" : "=r"(got) : "r"(vl));
    (void) got;
}

static void vset(unsigned long vl, unsigned long vtype)
{
    unsigned long got;
    __asm__ volatile("vsetvl %0, %1, %2" : "=r"(got) : "r"(vl), "r"(vtype));
    (void) got;
}

/* v8 = a known image, v16.. = the index image, both through vle8 at VLMAX. */
static uint8_t g_image[512] __attribute__((aligned(64)));

static void load_v8(uint8_t seed)
{
    for (unsigned long i = 0; i < sizeof(g_image); i++)
        g_image[i] = (uint8_t) (seed + 3u * i);
    __asm__ volatile("vsetvli t0, zero, e8, m2, tu, mu\n vle8.v v8, (%0)"
                     :
                     : "r"(g_image)
                     : "t0", "memory");
}

static void load_indices(const uint64_t *idx, unsigned long n, unsigned width)
{
    for (unsigned long i = 0; i < n; i++)
        for (unsigned b = 0; b < width; b++)
            g_image[i * width + b] = (uint8_t) (idx[i] >> (8u * b));
    __asm__ volatile("vsetvli t0, zero, e8, m4, tu, mu\n vle8.v v16, (%0)"
                     :
                     : "r"(g_image)
                     : "t0", "memory");
}

static void dump_v8(uint8_t *out)
{
    __asm__ volatile("vsetvli t0, zero, e8, m2, tu, mu\n vse8.v v8, (%0)"
                     :
                     : "r"(out)
                     : "t0", "memory");
}

static uint8_t g_dump[512] __attribute__((aligned(64)));

/* Check that element i of v8 (EEW 4 bytes, nf fields) holds the bytes at
 * va(i) for i < vl, and that bytes past vl kept the seed. */
static void
check_load(const char *what, const unsigned long *va, unsigned long vl, unsigned nf, uint8_t seed)
{
    unsigned long vlenb = vt_vlenb();
    dump_v8(g_dump);
    for (unsigned f = 0; f < nf; f++) {
        for (unsigned long i = 0; i < vl; i++) {
            for (unsigned b = 0; b < 4u; b++) {
                unsigned long reg_byte = f * vlenb + i * 4u + b;
                uint8_t want = pat(pa_of(va[i] + f * 4u + b));
                if (g_dump[reg_byte] != want) {
                    VT_EQ(g_dump[reg_byte], want, what);
                    return;
                }
            }
        }
        for (unsigned long b = vl * 4u; b < vlenb; b++) {
            unsigned long reg_byte = f * vlenb + b;
            if (g_dump[reg_byte] != (uint8_t) (seed + 3u * reg_byte)) {
                VT_EQ(g_dump[reg_byte], (uint8_t) (seed + 3u * reg_byte), what);
                return;
            }
        }
    }
    VT_TRUE(1, what);
}

/* Check memory after a store of v8's image to va(i), then restore it. */
static void
check_store(const char *what, const unsigned long *va, unsigned long vl, unsigned nf, uint8_t seed)
{
    unsigned long vlenb = vt_vlenb();
    int ok = 1;
    for (unsigned f = 0; f < nf && ok; f++) {
        for (unsigned long i = 0; i < vl && ok; i++) {
            for (unsigned b = 0; b < 4u; b++) {
                unsigned long pa = pa_of(va[i] + f * 4u + b);
                uint8_t want = (uint8_t) (seed + 3u * (f * vlenb + i * 4u + b));
                uint8_t got = *(volatile uint8_t *) pa;
                if (got != want) {
                    VT_EQ(got, want, what);
                    ok = 0;
                    break;
                }
            }
        }
    }
    if (ok)
        VT_TRUE(1, what);
    for (unsigned f = 0; f < nf; f++)
        for (unsigned long i = 0; i < vl; i++)
            for (unsigned b = 0; b < 4u; b++) {
                unsigned long pa = pa_of(va[i] + f * 4u + b);
                *(volatile uint8_t *) pa = pat(pa);
            }
    __asm__ volatile("fence rw, rw" ::: "memory");
}

/* One strided load and store, e32, from base with the given stride. */
static void strided_case(const char *load_what,
                         const char *store_what,
                         unsigned long base,
                         long stride,
                         unsigned long vl)
{
    unsigned long va[64];
    for (unsigned long i = 0; i < vl; i++)
        va[i] = base + (unsigned long) ((long) i * stride);
    load_v8(0x11);
    vset_e32(vl);
    RUN_S(VLSE32, base, stride);
    check_load(load_what, va, vl, 1, 0x11);
    load_v8(0x22);
    vset_e32(vl);
    RUN_S(VSSE32, base, stride);
    check_store(store_what, va, vl, 1, 0x22);
}

/* One indexed load and store, e32 data, index width 1, 2, 4 or 8 bytes. */
static void indexed_case(const char *load_what,
                         const char *store_what,
                         unsigned long base,
                         const uint64_t *idx,
                         unsigned long vl,
                         unsigned width)
{
    unsigned long va[64];
    for (unsigned long i = 0; i < vl; i++)
        va[i] = base + idx[i];
    load_indices(idx, vl, width);
    load_v8(0x33);
    vset_e32(vl);
    switch (width) {
        case 1:
            RUN_S(VLUXEI(0), base, 0);
            break;
        case 2:
            RUN_S(VLUXEI(5), base, 0);
            break;
        case 4:
            RUN_S(VLUXEI(6), base, 0);
            break;
        default:
            RUN_S(VLUXEI(7), base, 0);
            break;
    }
    check_load(load_what, va, vl, 1, 0x33);
    load_v8(0x44);
    vset_e32(vl);
    switch (width) {
        case 1:
            RUN_S(VSUXEI(0), base, 0);
            break;
        case 2:
            RUN_S(VSUXEI(5), base, 0);
            break;
        case 4:
            RUN_S(VSUXEI(6), base, 0);
            break;
        default:
            RUN_S(VSUXEI(7), base, 0);
            break;
    }
    check_store(store_what, va, vl, 1, 0x44);
}

static void test_patterns(void)
{
    unsigned long n = g_vlmax < 16u ? g_vlmax : 16u;
    uint64_t idx[64];
    /* 1. One page, two pages (straddling elements included), a page per
     * element, negative stride. */
    strided_case("one page vlse32", "one page vsse32", VA_BASE + 0x100u, 8, n);
    strided_case("two pages vlse32", "two pages vsse32", VA_BASE + 4096u - 4u * n - 2u, 8, n);
    strided_case("page per element vlse32",
                 "page per element vsse32",
                 VA_BASE + 0x40u,
                 4096 + 4,
                 n < 5u ? n : 5u);
    strided_case("negative stride vlse32",
                 "negative stride vsse32",
                 VA_BASE + 3u * 4096u + 0x80u,
                 -1500,
                 n < 6u ? n : 6u);
    /* Every index width: one page, two pages alternating, three in turn. */
    static const unsigned widths[4] = {1, 2, 4, 8};
    for (unsigned w = 0; w < 4u; w++) {
        unsigned width = widths[w];
        for (unsigned long i = 0; i < n; i++)
            idx[i] = 8u * i;
        indexed_case("one page vluxei", "one page vsuxei", VA_BASE + 0x200u, idx, n, width);
        if (width == 1)
            continue;
        for (unsigned long i = 0; i < n; i++)
            idx[i] = 0x10u + 8u * i + 4096u * (i & 1u);
        indexed_case("two pages vluxei", "two pages vsuxei", VA_BASE, idx, n, width);
        for (unsigned long i = 0; i < n; i++)
            idx[i] = 0x30u + 4u * i + 4096u * (i % 3u);
        indexed_case("three pages vluxei", "three pages vsuxei", VA_BASE, idx, n, width);
    }
    /* Two split loads or stores fill all four slots. Element 2's first page
     * replaces the entry that supplied the copy for its second page. */
    idx[0] = 0x1FFEu;
    idx[1] = 0x3FFEu;
    idx[2] = 0x0FFEu;
    idx[3] = 0x1FF0u;
    indexed_case("evicted copy vluxei32", "evicted copy vsuxei32", VA_BASE, idx, 4, 4);
    /* Two-field segments on one page and across a page. */
    unsigned long va[64];
    for (unsigned long i = 0; i < n; i++)
        va[i] = VA_BASE + 2u * 4096u - 8u * (n / 2u) + 8u * i;
    load_v8(0x55);
    vset_e32(n);
    RUN_S(VLSEG2E32, va[0], 0);
    check_load("segment vlseg2e32", va, n, 2, 0x55);
    load_v8(0x66);
    vset_e32(n);
    RUN_S(VSSEG2E32, va[0], 0);
    check_store("segment vsseg2e32", va, n, 2, 0x66);
    /* 2. A 2 MiB leaf: four of its 4 KiB pages, each with its own frame. */
    strided_case(
        "superpage vlse32", "superpage vsse32", VA_SUPER + 0x80u, 4096 + 8, n < 4u ? n : 4u);
}

/* 3-4. Retry after an invalid-to-valid PTE store, and a lost permission. */
static void test_pte_changes(void)
{
    volatile unsigned long *l0 = (volatile unsigned long *) PT_L0;
    unsigned long va[8];
    /* Pages 5 and 6 one element each, after two on page 4. */
    l0[6] = 0;
    sfence();
    for (unsigned long i = 0; i < 4u; i++)
        va[i] = VA_BASE + 4u * 4096u + 0x10u + (i < 2u ? 0x40u * i : 4096u * (i - 1u));
    uint64_t idx[4];
    for (unsigned long i = 0; i < 4u; i++)
        idx[i] = va[i] - VA_BASE;
    load_indices(idx, 4, 8);
    load_v8(0x77);
    vset_e32(4);
    FAULT_S(VLUXEI(7), VA_BASE, 0);
    VT_EQ(vt_trap_count, 1, "invalid PTE faults once");
    VT_EQ(vt_trap_cause, CAUSE_LOAD_PAGE, "invalid PTE load page fault");
    VT_EQ(vt_trap_vstart, 3, "invalid PTE faults at element 3");
    VT_EQ(vt_trap_tval, va[3], "invalid PTE xtval");
    check_load("before invalid PTE retry", va, 3, 1, 0x77);
    VT_EQ(vt_trap_count, 1, "fault register readback");
    /* Make the leaf valid with a store and no fence, then retry from vstart. */
    l0[6] = PTE_PPN(FRAMES + 6u * 4096u) | PTE_RW;
    vt_trap_clear();
    __asm__ volatile("csrw vstart, %0" : : "r"(3ul));
    vset_e32(4);
    __asm__ volatile("csrw vstart, %0" : : "r"(3ul));
    RUN_S(VLUXEI(7), VA_BASE, 0);
    VT_EQ(vt_trap_count, 0, "valid PTE retry succeeds");
    check_load("invalid to valid retry", va, 4, 1, 0x77);
    /* A store to page 3, then the same store after write permission is
     * removed: it faults on element 0 and writes nothing. */
    unsigned long n = g_vlmax < 8u ? g_vlmax : 8u;
    for (unsigned long i = 0; i < n; i++)
        va[i] = VA_BASE + 3u * 4096u + 0x300u + 8u * i;
    load_v8(0x13);
    vset_e32(n);
    RUN_S(VSSE32, va[0], 8);
    check_store("store before permission change", va, n, 1, 0x13);
    l0[3] = PTE_PPN(FRAMES + 3u * 4096u) | PTE_V | PTE_R | PTE_A;
    sfence();
    load_v8(0x24);
    vset_e32(n);
    FAULT_S(VSSE32, va[0], 8);
    VT_EQ(vt_trap_tval, va[0], "lost write permission xtval");
    VT_EQ(vt_trap_cause, CAUSE_STORE_PAGE, "store after write removed page-faults");
    VT_EQ(vt_trap_vstart, 0, "store after write removed faults at element 0");
    int untouched = 1;
    for (unsigned long i = 0; i < n; i++)
        for (unsigned b = 0; b < 4u; b++) {
            unsigned long pa = pa_of(va[i] + b);
            if (*(volatile uint8_t *) pa != pat(pa))
                untouched = 0;
        }
    VT_TRUE(untouched, "store after write removed writes nothing");
    dump_v8(g_dump);
    for (unsigned long i = 0; i < vt_vlenb(); i++)
        VT_EQ(g_dump[i], (uint8_t) (0x24u + 3u * i), "permission fault preserves store source");
    l0[3] = PTE_PPN(FRAMES + 3u * 4096u) | PTE_RW;
    sfence();
    VT_EQ(vt_trap_count, 1, "permission fault readback");
    vt_trap_clear();
}

static void check_preserved(unsigned start, unsigned end, uint8_t seed)
{
    for (unsigned i = start; i < end; i++)
        VT_EQ(g_dump[i], (uint8_t) (seed + 3u * i), "undisturbed fault bytes");
}

/* 5-6. Svpbmt NC fallback, and the canonical boundary. */
static void test_nc_and_canonical(void)
{
    unsigned long n = g_vlmax < 8u ? g_vlmax : 8u;
    uint64_t idx[64];
    for (unsigned long i = 0; i < n; i++)
        idx[i] = 0x500u + 8u * i + (i & 1u) * NC_PAGE * 4096u;
    indexed_case(
        "cached and NC pages vluxei32", "cached and NC pages vsuxei32", VA_BASE, idx, n, 4);
    /* e64 elements, x10 = 0: element 0 at VA_HIGH + 0x10; element 1 at
     * 0x3f_ffff_fffc straddles into 0x40_0000_0000. */
    uint64_t can[2] = {VA_HIGH + 0x10u, VA_TOP + 0xFFCu};
    load_indices(can, 2, 8);
    load_v8(0xd3);
    vset(2, VT_VTYPE(VT_E64, VT_M1, 0));
    FAULT_S(".insn r 0x07, 7, 0x03, x8, %0, x16", 0ul, 0);
    VT_EQ(vt_trap_cause, CAUSE_LOAD_PAGE, "noncanonical second page faults");
    VT_EQ(vt_trap_vstart, 1, "noncanonical second page faults at element 1");
    VT_EQ(vt_trap_tval, 0x4000000000ul, "noncanonical second page xtval is its base");
    dump_v8(g_dump);
    for (unsigned b = 0; b < 8; b++)
        VT_EQ(g_dump[b], pat(pa_of(VA_HIGH + 0x10u + b)), "canonical prefix");
    check_preserved(8, vt_vlenb(), 0xd3);
    VT_EQ(vt_trap_count, 1, "canonical fault readback");
    vt_trap_clear();
    uint64_t can0[2] = {VA_HIGH + 0x10u, 0x4000000010ul};
    load_indices(can0, 2, 8);
    load_v8(0xd3);
    vset(2, VT_VTYPE(VT_E64, VT_M1, 0));
    FAULT_S(".insn r 0x07, 7, 0x03, x8, %0, x16", 0ul, 0);
    VT_EQ(vt_trap_cause, CAUSE_LOAD_PAGE, "noncanonical first page faults");
    VT_EQ(vt_trap_vstart, 1, "noncanonical first page faults at element 1");
    VT_EQ(vt_trap_tval, 0x4000000010ul, "noncanonical first page xtval is the address");
    dump_v8(g_dump);
    for (unsigned b = 0; b < 8; b++)
        VT_EQ(g_dump[b], pat(pa_of(VA_HIGH + 0x10u + b)), "canonical prefix");
    check_preserved(8, vt_vlenb(), 0xd3);
    VT_EQ(vt_trap_count, 1, "canonical fault readback");
    vt_trap_clear();
}

/* Five back-to-back instructions, translated (mprv = 1) or bare. The
 * instruction text names the base as %2 and the stride as %4. */
#define TIME5(insn_asm, base, arg, mprv)                                                           \
    ({                                                                                             \
        uint64_t c0_, c1_;                                                                         \
        __asm__ volatile("beqz %3, 1f\n" MPRV_S_ON "1:\n fence rw, rw\n csrr %0, cycle\n" insn_asm \
                         "\n" insn_asm "\n" insn_asm "\n" insn_asm "\n" insn_asm                   \
                         "\n csrr %1, cycle\n" MPRV_OFF "fence rw, rw\n"                           \
                         : "=&r"(c0_), "=&r"(c1_)                                                  \
                         : "r"(base), "r"(mprv), "r"(arg)                                          \
                         : "t1", "memory");                                                        \
        c1_ - c0_;                                                                                 \
    })

static void report(const char *name, uint64_t cyc)
{
    VT_EQ(vt_trap_count, 0, "benchmark trap count");
    VT_TRUE(cyc >= 5 && cyc < 4000000, "five-operation duration");
    vt_puts("BENCH ");
    vt_puts(name);
    vt_puts(": ");
    vt_dec(cyc);
    vt_puts(" cyc/5 ops (");
    vt_dec(cyc / 5u);
    vt_puts(".");
    vt_dec((cyc % 5u) * 2u);
    vt_puts(" cyc/op)\r\n");
}

static void bench(void)
{
    unsigned long n = g_vlmax;
    uint64_t idx[64];
    for (unsigned long i = 0; i < n; i++)
        idx[i] = 8u * i;
    load_indices(idx, n, 4);
    load_v8(0x01);
    vset_e32(n);
    for (unsigned mprv = 0; mprv < 2u; mprv++) {
        unsigned long base = mprv ? VA_BASE + 0x400u : FRAMES + 0x400u;
        unsigned long two = mprv ? VA_BASE + 4096u - 4u * n : FRAMES + 4096u - 4u * n;
        /* Warm the walker, the caches and the line clients. */
        (void) TIME5(".insn r 0x07, 6, 0x05, x8, %2, %4", base, 8l, mprv);
        VT_EQ(vt_trap_count, 0, "warmup trap count");
        uint64_t c;
        c = TIME5(".insn r 0x07, 6, 0x05, x8, %2, %4", base, 8l, mprv);
        report(mprv ? "sv39 vlse32 stride 8 one page" : "bare vlse32 stride 8 one page", c);
        c = TIME5(".insn r 0x27, 6, 0x05, x8, %2, %4", base, 8l, mprv);
        report(mprv ? "sv39 vsse32 stride 8 one page" : "bare vsse32 stride 8 one page", c);
        c = TIME5(".insn r 0x07, 6, 0x03, x8, %2, x16", base, 0l, mprv);
        report(mprv ? "sv39 vluxei32 offsets 8i one page" : "bare vluxei32 offsets 8i one page", c);
        c = TIME5(".insn r 0x27, 6, 0x03, x8, %2, x16", base, 0l, mprv);
        report(mprv ? "sv39 vsuxei32 offsets 8i one page" : "bare vsuxei32 offsets 8i one page", c);
        c = TIME5(".insn r 0x07, 6, 0x11, x8, %2, x0", base, 0l, mprv);
        report(mprv ? "sv39 vlseg2e32 one page" : "bare vlseg2e32 one page", c);
        c = TIME5(".insn r 0x27, 6, 0x11, x8, %2, x0", base, 0l, mprv);
        report(mprv ? "sv39 vsseg2e32 one page" : "bare vsseg2e32 one page", c);
        c = TIME5(".insn r 0x07, 6, 0x05, x8, %2, %4", two, 8l, mprv);
        report(mprv ? "sv39 vlse32 stride 8 two pages" : "bare vlse32 stride 8 two pages", c);
        vset_e32(4);
        c = TIME5(".insn r 0x07, 6, 0x05, x8, %2, %4", base, 4096l + 8l, mprv);
        report(mprv ? "sv39 vlse32 vl 4 page per element" : "bare vlse32 vl 4 page per element", c);
        vset_e32(n);
    }
}

static volatile unsigned long g_edge_return __attribute__((used));

/* A fault and the success ECALL both return directly to the M-mode caller. */
__attribute__((naked, aligned(4))) static void edge_trap(void)
{
    __asm__ volatile("la t1, vt_trap_count\n ld t0, 0(t1)\n addi t0, t0, 1\n sd t0, 0(t1)\n"
                     "csrr t0, mcause\n la t1, vt_trap_cause\n sd t0, 0(t1)\n"
                     "csrr t0, mepc\n la t1, vt_trap_epc\n sd t0, 0(t1)\n"
                     "csrr t0, mtval\n la t1, vt_trap_tval\n sd t0, 0(t1)\n"
                     "csrrw t0, vstart, zero\n la t1, vt_trap_vstart\n sd t0, 0(t1)\n"
                     "la t1, g_edge_return\n ld t0, 0(t1)\n csrw mepc, t0\n"
                     "li t0, 0x1800\n csrs mstatus, t0\n mret\n");
}

static unsigned long run_s_edge_load(const char *probe, unsigned long base, unsigned long stride)
{
    unsigned long epc = VA_EDGE_CODE + ((unsigned long) probe & 0xfffu);
    VT_EQ(vt_trap_count, 0, "S-mode probe setup");
    vt_trap_clear();
    VT_CSR_WRITE(mtvec, (unsigned long) &edge_trap);
    __asm__ volatile("la t0, 1f\n la t1, g_edge_return\n sd t0, 0(t1)\n"
                     "li t0, 0x1800\n csrc mstatus, t0\n"
                     "li t0, 0x800\n csrs mstatus, t0\n"
                     "csrw mepc, %0\n mv a0, %1\n mv a1, %2\n mret\n"
                     "1:\n"
                     :
                     : "r"(epc), "r"(base), "r"(stride)
                     : "a0", "a1", "t0", "t1", "memory");
    VT_CSR_WRITE(mtvec, (unsigned long) vt_trap_entry);
    return epc;
}

static void check_edge_trap(const char *what,
                            unsigned long epc,
                            unsigned long cause,
                            unsigned long tval,
                            unsigned long vstart)
{
    VT_EQ(vt_trap_count, 1, what);
    VT_EQ(vt_trap_cause, cause, what);
    VT_EQ(vt_trap_epc, epc, what);
    VT_EQ(vt_trap_tval, tval, what);
    VT_EQ(vt_trap_vstart, vstart, what);
    vt_trap_clear();
}

static void
check_edge_bytes(const char *what, const uint8_t *data, unsigned long va, unsigned long bytes)
{
    for (unsigned long i = 0; i < bytes; i++)
        VT_EQ(data[i], pat(pa_of(va + i)), what);
}

static void test_s_address_edges(void)
{
    volatile unsigned long *l0t = (volatile unsigned long *) PT_L0_TOP;
    fill(PA_BELOW_TOP, 4096u);
    l0t[0x1FE] = PTE_PPN(PA_BELOW_TOP) | PTE_RW;
    l0t[0x1FD] = PTE_PPN(edge_ff) | PTE_V | PTE_X | PTE_A;
    sfence();
    VT_CSR_WRITE(medeleg, 0);

    load_v8(0xb7);
    vset(4, VT_VTYPE(VT_E64, VT_M1, 0));
    g_image[0] = 0x0e;
    __asm__ volatile("vlm.v v0, (%0)" : : "r"(g_image) : "memory");
    unsigned long epc = run_s_edge_load(edge_ff, VA_NONCANONICAL - 8u, 0);
    check_edge_trap("Sv39 masked vle64ff reaches ECALL", epc + 4u, CAUSE_S_ECALL, 0, 0);
    VT_EQ(VT_CSR_READ(vl), 1, "Sv39 masked vle64ff trims vl to 1");
    dump_v8(g_dump);
    for (unsigned i = 0; i < 8; i++)
        VT_EQ(g_dump[i], 0xb7u + 3u * i, "Sv39 masked vle64ff leaves element 0 undisturbed");

    check_preserved(8, 32, 0xb7);
    load_v8(0xc5);
    vset_e32(4);
    epc = run_s_edge_load(edge_zero_stride, VA_NONCANONICAL, 0);
    check_edge_trap("Sv39 vlse32 x0", epc, CAUSE_LOAD_PAGE, VA_NONCANONICAL, 0);

    dump_v8(g_dump);
    check_preserved(0, 32, 0xc5);

    static const uint64_t indices[8] = {VA_BASE + 0x10u,
                                        VA_BASE + 0x38u,
                                        VA_BASE + 0x50u,
                                        VA_BASE + 0x68u,
                                        VA_BASE + 0x98u,
                                        VA_NONCANONICAL,
                                        VA_BASE + 0xa8u,
                                        VA_BASE + 0xb0u};
    load_v8(0x25);
    vset(8, VT_VTYPE(VT_E64, VT_M2, 0));
    __asm__ volatile("vle64.v v4, (%0)" : : "r"(indices) : "memory");
    epc = run_s_edge_load(edge_index, 0, 0);
    check_edge_trap("Sv39 vluxei64 index in v5", epc, CAUSE_LOAD_PAGE, VA_NONCANONICAL, 5);
    dump_v8(g_dump);
    for (unsigned i = 0; i < 5; i++)
        check_edge_bytes("Sv39 vluxei64 elements before the fault", g_dump + i * 8u, indices[i], 8);

    check_preserved(40, 64, 0x25);
    __asm__ volatile("vsetvli t0, zero, e8, m8, tu, mu\n vmv.v.i v8, 0" : : : "t0", "memory");
    vset_e32(1); /* Whole-register loads count by their encoded EEW. */
    epc = run_s_edge_load(edge_whole, VA_NONCANONICAL - 128u, 0);
    check_edge_trap("Sv39 vl8re64", epc, CAUSE_LOAD_PAGE, VA_NONCANONICAL, 16);
    __asm__ volatile("vs8r.v v8, (%0)" : : "r"(g_dump) : "memory");
    check_edge_bytes("Sv39 vl8re64 v8 through v11", g_dump, VA_NONCANONICAL - 128u, 128);

    for (unsigned i = 128; i < 256; i++)
        VT_EQ(g_dump[i], 0, "vl8re64 preserved bytes");

    load_v8(0x6a);
    vset(64, VT_VTYPE(VT_E8, VT_M2, 0));
    epc = run_s_edge_load(edge_mask, VA_NONCANONICAL - 4u, 0);
    check_edge_trap("Sv39 vlm byte index", epc, CAUSE_LOAD_PAGE, VA_NONCANONICAL, 4);
    dump_v8(g_dump);
    check_edge_bytes("Sv39 vlm bytes before the fault", g_dump, VA_NONCANONICAL - 4u, 4);

    check_preserved(4, 32, 0x6a);
    load_v8(0x87);
    vset_e32(2);
    epc = run_s_edge_load(edge_straddle, VA_TOP - 2u, 4096u);
    check_edge_trap("Sv39 vlse32 straddling element", epc, CAUSE_LOAD_PAGE, VA_NONCANONICAL, 1);
    dump_v8(g_dump);
    check_edge_bytes("Sv39 vlse32 first straddling element", g_dump, VA_TOP - 2u, 4);
    check_preserved(4, 32, 0x87);
    vt_puts("Sv39 S-mode address edges checked\r\n");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    g_vlmax = vt_vlenb() / 4u;
    fill_all();
    setup_sv39();
    test_patterns();
    test_pte_changes();
    test_nc_and_canonical();
    bench();
    VT_EQ(vt_trap_count, 0, "benchmark completed without traps");
    if (vt_vlenb() == 32u)
        test_s_address_edges();
    __asm__ volatile("csrw satp, zero\n sfence.vma" ::: "memory");
    VT_EQ(vt_trap_count, 0, "unexpected trap after benchmark");
    return vt_finish("vec_page_reuse_test");
}
