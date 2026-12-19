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
 * Sv39 page-table walks must see page-table stores that
 * are still dirty in the L1D, with no sfence.vma in between.
 *
 * Each ReadOncePTW probes the L1D through the home. A dirty resident sector
 * or absorbed PutM supplies the current PTE bytes. Publishing a child table
 * before sfence.vma must preserve the ordering of its contents and its parent
 * pointer. Reading only the home image could combine that pointer with stale
 * child PTEs.
 *
 * Each iteration uses a 2 MiB VA region R, a new child PTE page T, and a
 * target page tp inside R:
 *
 *   S1  Seed T with stale content and map R with a 2 MiB leaf.
 *   S2  Evict the target seed sector to the home and read it back, then
 *       sfence.vma to clear the DTLB.
 *   S3  Load from R to install its DTLB entry and check the initial signature.
 *   S4  Touch 24 other superpages. Only the remap case then clears
 *       the old PMD and executes sfence.vma.
 *   S5  Fill T with leaves mapping R -> P1 page by page, fence w,w, and point
 *       PMD[R] at T. T's lines and the PMD line are dirty in the L1D.
 *   S6  Evict only the PMD line to L2 and confirm L2 holds the new pointer.
 *   S7  Load R+tp. The DTLB misses, and the walk reads the new PMD pointer
 *       and then T's entry, whose line is still dirty in the L1D.
 *
 * S5 through S7 contain no sfence.vma or fence.i. The publication check
 * depends on ordered stores and the home probe, without a translation fence.
 *
 * INVALID seeds V=0, so stale PTEs cause a load page fault (13). DECOY seeds
 * legal leaves pointing to a decoy frame, so stale PTEs return wrong data
 * without faulting. Set A and D to avoid Svade faults. Both cases require
 * the exact P1 signature without a fault. The original six cases keep the
 * same mapping because software has not fenced a change of physical target.
 * A seventh case retires the old superpage with SFENCE before S5, so S3 and
 * S7 can require different physical frames. S5 through S7 stay unfenced.
 *
 * M-mode fetch stays untranslated; data accesses use short MPRV windows
 * (MPP=S, MPRV=1). Fixed DDR addresses hold page tables and data in either
 * memory configuration; the stack stays in uncached low BRAM.
 */

#include "cache_evict.h"
#include "uart.h"
#include <stdint.h>

/* ------------------------------------------------------------------ *
 * Physical layout (cached DDR, inside the 64 MiB simulation model,
 * clear of any program image). The L1D is 128 KiB and 4-way with 32 B
 * lines: set = PA[14:5], so the L1D "set block" of a 4 KiB page is
 * PA[14:12] (= (PA>>12)&0x7). Lines in the same block share sets, but in the
 * test window no set holds as many of the lines below as it has ways, so
 * only the alias stores evict anything.
 *
 *   block 0  PT_ROOT      0x8300_0000  Sv39 root (level 2)
 *   block 1  PT_PMD       0x8300_1000  level-1 table (R + filler entries)
 *   block 2  T page 0     0x8300_2000  child level-0 table
 *   block 3  DECOY_FRAME  0x8300_3000  wrong-data frame for the DECOY flavor
 *   block 4  OUT_SCRATCH  0x8300_4000  test-window outputs (safe set)
 *   block 6  T page 1     0x8300_6000
 *   block 2  T page 2     0x8300_A000
 *   block 1  ALIAS        0x8302_1xxx  PMD_line + k * 0x20000, k = 1..5
 *                                      (evict scratch, to 0x830A_1xxx)
 *   OLD      0x8320_0000  companion's initial physical region
 *   P1       0x8340_0000  R's physical 2 MiB region (2 MiB aligned)
 *   P_FILLER 0x8380_0000  filler superpage target (2 MiB aligned)
 * ------------------------------------------------------------------ */
#define PT_ROOT 0x83000000ul
#define PT_PMD 0x83001000ul
#define DECOY_FRAME 0x83003000ul
#define OUT_SCRATCH 0x83004000ul
#define OLD_BASE 0x83200000ul /* companion superpage, distinct from P1 */
#define P1_BASE 0x83400000ul
#define P_FILLER 0x83800000ul
#define L1D_ALIAS_STRIDE 0x20000ul /* 128 KiB: same L1D set, different tag */

static const unsigned long T_PAGES[3] = {
    0x83002000ul,
    0x83006000ul,
    0x8300A000ul,
};

/* Virtual layout: vpn2 = 0 for everything, so root[0] -> PT_PMD.
 *   R:       vpn1 = Rv1;   VA = Rv1 << 21
 *   fillers: vpn1 = 0x80 .. 0x97 (24 superpages OUTSIDE any R). */
#define R_VA(rv1) (((unsigned long) (rv1)) << 21)
#define FILLER_VA(i) (((unsigned long) (0x80 + (i))) << 21)
#define NUM_FILLERS 24u

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_W (1ul << 2)
#define PTE_X (1ul << 3)
#define PTE_U (1ul << 4)
#define PTE_A (1ul << 6)
#define PTE_D (1ul << 7)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)

#define PTE_LEAF_RW (PTE_V | PTE_R | PTE_W | PTE_A | PTE_D) /* 0xC7 */
#define PTE_LEAF_RO_A (PTE_V | PTE_R | PTE_A | PTE_D)       /* 0xC3, A set */
#define PTE_PTR (PTE_V)                                     /* non-leaf */

#define SATP_SV39 (8ul << 60)

enum {
    FLAVOR_INVALID = 0, /* stale seed decodes V=0 -> torn walk page-faults */
    FLAVOR_DECOY = 1,   /* stale seed is a legal A-set leaf -> wrong data  */
};

struct iter_cfg {
    unsigned rv1;    /* PMD index (vpn1) for R */
    unsigned tp;     /* target 4 KiB page within R (vpn0); also its P1 block */
    unsigned t_page; /* index into T_PAGES */
    unsigned flavor;
    unsigned remap; /* fence the old superpage out before publication */
};

/* Each tp keeps R's target P1 page (L1D block tp&0x7) off T's blocks {2,6}.
 * It may share a set block with the other reserved pages, adding one line to
 * sets that have four ways. */
static const struct iter_cfg CFGS[] = {
    {0x20, 12, 0, FLAVOR_INVALID, 0},
    {0x21, 5, 1, FLAVOR_DECOY, 0},
    {0x22, 7, 2, FLAVOR_INVALID, 0},
    {0x23, 8, 0, FLAVOR_DECOY, 0},
    {0x24, 9, 1, FLAVOR_INVALID, 0},
    {0x25, 11, 2, FLAVOR_DECOY, 0},
    {0x26, 13, 0, FLAVOR_DECOY, 1},
};
#define NUM_CFGS (sizeof(CFGS) / sizeof(CFGS[0]))

/* ------------------------------------------------------------------ *
 * Trap plumbing (vm_test shape). A trap sets MPP=M, so the handler's own
 * data accesses are untranslated even with MPRV up. The handler records
 * the first trap of a window and returns in M-mode (MPP=M forced) to the
 * mscratch continuation, which drops MPRV before any data access.
 * ------------------------------------------------------------------ */
static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tval;
static volatile unsigned long g_ld_val; /* value captured by translated_load  */

__attribute__((naked, aligned(4))) static void ptw_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "la   t1, g_cause\n"
                     "ld   t2, 0(t1)\n"
                     "li   t3, -1\n"
                     "bne  t2, t3, 2f\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la   t1, g_epc\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la   t1, g_tval\n"
                     "sd   t0, 0(t1)\n"
                     "2:\n"
                     "csrr t0, mscratch\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n" /* MPP=M so mret returns to M-mode */
                     "csrs mstatus, t0\n"
                     "mret\n");
}

static inline void set_trap_handler(void (*h)(void))
{
    __asm__ volatile("csrw mtvec, %0" : : "r"(h));
}

static inline void sfence_vma(void)
{
    __asm__ volatile("sfence.vma" ::: "memory");
}

static inline void write_satp(unsigned long v)
{
    __asm__ volatile("csrw satp, %0" : : "r"(v));
}

/* One translated (S-mode, MPRV) load of `va`. Returns the loaded value on the
 * no-fault path; g_cause stays ~0 on success, or holds the trap cause on a
 * fault. The result goes to a global, so use this only outside S5 through S7. */
static unsigned long translated_load(unsigned long va)
{
    g_cause = ~0ul;
    g_epc = ~0ul;
    g_tval = ~0ul;
    g_ld_val = 0xBADul;
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x1800\n csrc mstatus, t0\n"  /* MPP <- 0 */
                     "li   t0, 0x0800\n csrs mstatus, t0\n"  /* MPP <- S */
                     "li   t0, 0x20000\n csrs mstatus, t0\n" /* MPRV <- 1 */
                     "ld   t2, 0(%0)\n"                      /* translated load */
                     "li   t0, 0x20000\n csrc mstatus, t0\n" /* drop MPRV (no fault) */
                     "la   t1, g_ld_val\n sd t2, 0(t1)\n"    /* capture (untranslated) */
                     "1:\n"
                     "li   t0, 0x20000\n csrc mstatus, t0\n" /* drop MPRV (fault path) */
                     :
                     : "r"(va)
                     : "t0", "t1", "t2", "memory");
    return g_ld_val;
}

static inline void sd_phys(unsigned long addr, unsigned long v)
{
    *(volatile unsigned long *) addr = v;
}

static inline unsigned long ld_phys(unsigned long addr)
{
    return *(volatile unsigned long *) addr;
}

static unsigned long sig1_of(unsigned iter, unsigned tp)
{
    return 0x5100000000000000ul | ((unsigned long) iter << 32) | ((unsigned long) tp << 12);
}

static unsigned long sigd_of(unsigned iter, unsigned tp)
{
    return 0xDEC0000000000000ul | ((unsigned long) iter << 32) | ((unsigned long) tp << 12);
}

/* Build the parts of the page tables that never change across iterations:
 * the root's single entry and the 24 filler superpages. */
static void build_static_tables(void)
{
    volatile unsigned long *root = (volatile unsigned long *) PT_ROOT;
    volatile unsigned long *pmd = (volatile unsigned long *) PT_PMD;

    for (int i = 0; i < 512; i++) {
        root[i] = 0;
        pmd[i] = 0;
    }
    root[0] = PTE_PPN(PT_PMD) | PTE_PTR;

    /* Filler 2 MiB leaves -> one shared physical frame; distinct vpn1 each. */
    for (unsigned i = 0; i < NUM_FILLERS; i++)
        pmd[0x80 + i] = PTE_PPN(P_FILLER) | PTE_LEAF_RW;

    /* Zero the decoy frame's target word. */
    sd_phys(DECOY_FRAME, 0); /* placeholder; per-iter value set in do_iter */
    (void) ld_phys(P_FILLER);
}

/* Returns 1 if the iteration passed (no fault AND exact P1 signature). */
static int do_iter(unsigned iter, const struct iter_cfg *c)
{
    const unsigned long T = T_PAGES[c->t_page];
    const unsigned long r_va = R_VA(c->rv1) + (unsigned long) c->tp * 4096ul;
    const unsigned long p1_target = P1_BASE + (unsigned long) c->tp * 4096ul;
    const unsigned long sig1 = sig1_of(iter, c->tp);
    const unsigned long old_base = c->remap ? OLD_BASE : P1_BASE;
    const unsigned long old_sig = c->remap ? ~sig1 : sig1;
    const unsigned long sigd = sigd_of(iter, c->tp);
    const unsigned long pmd_entry = PT_PMD + (unsigned long) c->rv1 * 8ul;
    const unsigned long pmd_line = pmd_entry & ~31ul;
    const unsigned long alias = pmd_line + L1D_ALIAS_STRIDE;
    const unsigned long pmd_ptr = PTE_PPN(T) | PTE_PTR;
    const unsigned long seed =
        (c->flavor == FLAVOR_DECOY) ? (PTE_PPN(DECOY_FRAME) | PTE_LEAF_RO_A) : 0ul;

    volatile unsigned long *pmd = (volatile unsigned long *) PT_PMD;
    volatile unsigned long *t = (volatile unsigned long *) T;

    /* --- S1: seed the child page (the stale contents) and map R via a valid
     * 2 MiB leaf; seed R's P1 target word and the decoy word. --- */
    for (int k = 0; k < 512; k++)
        t[k] = seed;
    pmd[c->rv1] = PTE_PPN(old_base) | PTE_LEAF_RW;
    if (c->remap)
        sd_phys(OLD_BASE + (unsigned long) c->tp * 4096ul, old_sig);
    sd_phys(p1_target, sig1);
    if (c->flavor == FLAVOR_DECOY)
        sd_phys(DECOY_FRAME, sigd);

    /* S2: evict the target PTE sector so the home holds its seed. Each
     * alias store installs a line; dependent loads touch it for replacement.
     * Reading the seed back waits for its pending writeback to be ordered. */
    const unsigned long seed_addr = T + (unsigned long) c->tp * 8ul;
    const unsigned long seed_line = seed_addr & ~31ul;
    for (unsigned k = 1; k <= CACHE_EVICTING_LINES; k++) {
        const unsigned long a = seed_line + k * L1D_ALIAS_STRIDE;
        sd_phys(a, 0);
        (void) cache_touch_line(a + 8);
    }
    if (ld_phys(seed_addr) != seed) {
        uart_printf("  [setup] iter %u: seed readback mismatch\r\n", iter);
        return 0;
    }
    sfence_vma();
    write_satp(SATP_SV39 | (PT_ROOT >> 12));

    /* --- S3: install R's 2 MiB DTLB entry and confirm it reads its initial
     * signature (a torn walk later is therefore on a correctly mapped VA). --- */
    unsigned long r0 = translated_load(r_va);
    if (g_cause != ~0ul || r0 != old_sig) {
        uart_printf("  [setup] iter %u: baseline R read faulted/wrong: cause=%lx val=%lx "
                    "want=%lx\r\n",
                    iter,
                    g_cause,
                    r0,
                    old_sig);
        return 0;
    }

    /* --- S4: touch 24 distinct superpages outside R. The MPRV changes
     * also invalidate translations. The host checks the S7 miss and walk
     * directly, independently of the TLB replacement policy. --- */
    for (unsigned i = 0; i < NUM_FILLERS; i++) {
        (void) translated_load(FILLER_VA(i));
        if (g_cause != ~0ul) {
            uart_printf("  [setup] iter %u: filler %u faulted cause=%lx tval=%lx\r\n",
                        iter,
                        i,
                        g_cause,
                        g_tval);
            return 0;
        }
    }

    if (c->remap) {
        pmd[c->rv1] = 0;
        sfence_vma();
    }

    /* Output stores use L1D block 4, away from T's sets, so they cannot
     * evict dirty child lines. Initialize them before the test window. */
    sd_phys(OUT_SCRATCH + 0, 0xBADul); /* pmd readback  */
    sd_phys(OUT_SCRATCH + 8, 0xBADul); /* S7 load value */
    g_cause = ~0ul;
    g_epc = ~0ul;
    g_tval = ~0ul;

    /* --- S5/S6/S7 as one asm block, so no compiler-generated cached access
     * can slip between filling T and the S7 load. Apart from the stores to T,
     * every cached access here uses an L1D block distinct from T's lines. --- */
    __asm__ volatile(
        /* S5: fill all 512 PTEs of T (R page k -> P1 page k), leaving them
         * dirty in the L1D while L2 still holds the seed. */
        "  mv   t0, %[T]\n"
        "  mv   t1, %[P1]\n"
        "  li   t2, 512\n"
        "  li   t4, 4096\n"
        "5:\n"
        "  srli t3, t1, 12\n"
        "  slli t3, t3, 10\n"
        "  ori  t3, t3, 0xC7\n" /* V|R|W|A|D */
        "  sd   t3, 0(t0)\n"
        "  addi t0, t0, 8\n"
        "  add  t1, t1, t4\n"
        "  addi t2, t2, -1\n"
        "  bnez t2, 5b\n"
        "  fence w, w\n" /* PTE writes ordered before the PMD publish */
        /* S5b: publish the PMD pointer -> T (dirty in the L1D). */
        "  sd   %[pmdptr], 0(%[pmdent])\n"
        "  fence\n" /* PMD store settled into the L1D before eviction */
        /* S6a: evict only the PMD line with stores to the five lines 128 KiB
         * apart above it, in its L1D set: the PMD line is installed, and
         * after its store, five other lines of its set evict it from the
         * 4-way L1D whatever the set holds. A fill alone stays its set's next
         * victim, so each store is followed by a touch of its line
         * (cache_evict.h): a load of a doubleword the store did not write,
         * then a load of the next one that depends on it, a hit. A load
         * alone could be answered by the load path without displacing the
         * line. */
        "  mv   t6, %[alias]\n"
        "  li   t5, 0x20000\n" /* L1D_ALIAS_STRIDE */
        "  li   t2, 5\n"
        "6:\n"
        "  sd   x0, 0(t6)\n"
        "  ld   t3, 8(t6)\n"
        "  and  t4, t3, zero\n"
        "  add  t4, t4, t6\n"
        "  ld   t4, 16(t4)\n"
        "  add  t6, t6, t5\n"
        "  addi t2, t2, -1\n"
        "  bnez t2, 6b\n"
        "  fence\n" /* drain the committed stores before readback */
        /* S6b: reload the PMD line. It misses the L1D, and its fill waits for
         * the line's ordered writeback at the home,
         * so it reads the new pointer from L2. */
        "  ld   t5, 0(%[pmdent])\n"
        "  sd   t5, 0(%[scratch])\n"
        /* S7: translated load of R. The DTLB misses, and the walk reads the new
         * PMD pointer and then T's entry, whose line is still dirty in the
         * L1D. */
        "  la   t0, 1f\n csrw mscratch, t0\n"
        "  li   t0, 0x1800\n csrc mstatus, t0\n"
        "  li   t0, 0x0800\n csrs mstatus, t0\n"
        "  li   t0, 0x20000\n csrs mstatus, t0\n"
        "coherence_final_load: ld t6, 0(%[rva])\n"
        "  li   t0, 0x20000\n csrc mstatus, t0\n"
        "  sd   t6, 8(%[scratch])\n"
        "1:\n"
        "  li   t0, 0x20000\n csrc mstatus, t0\n"
        :
        : [T] "r"(T),
          [P1] "r"(P1_BASE),
          [pmdptr] "r"(pmd_ptr),
          [pmdent] "r"(pmd_entry),
          [alias] "r"(alias),
          [rva] "r"(r_va),
          [scratch] "r"(OUT_SCRATCH)
        : "t0", "t1", "t2", "t3", "t4", "t5", "t6", "memory");

    unsigned long pmd_readback = ld_phys(OUT_SCRATCH + 0);
    unsigned long r_val = ld_phys(OUT_SCRATCH + 8);
    int faulted = (g_cause != ~0ul);

    /* Require the new PMD pointer in L2. Otherwise the old 2 MiB leaf could
     * satisfy the load and hide a walker coherence failure. */
    int conditions_ok = (pmd_readback == pmd_ptr);

    int ok = conditions_ok && !faulted && (r_val == sig1);

    uart_printf("  iter %u %s R=%lx tp=%u T=%lx: ",
                iter,
                c->flavor == FLAVOR_DECOY ? "DECOY" : "INVALID",
                r_va,
                c->tp,
                T);
    if (!conditions_ok) {
        uart_printf("SETUP-FAIL pmd_readback=%lx want=%lx (eviction/writeback not confirmed)\r\n",
                    pmd_readback,
                    pmd_ptr);
    } else if (faulted) {
        uart_printf("FAIL torn walk faulted: cause=%lu tval=%lx epc=%lx (want value %lx)\r\n",
                    g_cause,
                    g_tval,
                    g_epc,
                    sig1);
    } else if (r_val != sig1) {
        uart_printf("FAIL torn walk mis-mapped: got %lx%s, want %lx\r\n",
                    r_val,
                    (r_val == sigd) ? " (the decoy signature)" : "",
                    sig1);
    } else {
        uart_printf("PASS value=%lx\r\n", r_val);
    }
    return ok;
}

int main(void)
{
    int all_ok = 1;

    uart_printf("\r\nptw_coherence_test: walker-vs-dirty-L1D coherence (%u iterations)\r\n",
                (unsigned) NUM_CFGS);

    set_trap_handler(&ptw_trap_handler);
    build_static_tables();

    for (unsigned i = 0; i < NUM_CFGS; i++)
        all_ok &= do_iter(i, &CFGS[i]);

    write_satp(0);

    uart_printf(all_ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
