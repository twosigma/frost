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
 * Directed test for odd-halfword slot-1 fast-BTB predictions, non-crossing
 * pending-prediction handoffs to odd targets, cache-line- and page-spanning
 * 32-bit branches/calls (including a faulting second page and RAS integrity),
 * overlapping 32-bit instructions across odd BTB entries, two compressed
 * branches with opposite outcomes in one word, and indirect calls between
 * Sv39 regions with arithmetic and conditional target selection.
 */

#include <stddef.h>
#include <stdint.h>

#include "trap.h"
#include "uart.h"

extern uint64_t ohp_case1a_loop(uint64_t iters);
extern uint64_t ohp_case1b_loop(uint64_t iters);
extern uint64_t ohp_case2_loop(uint64_t iters);
extern uint64_t ohp_case3a_line_end(uint64_t iters);
extern uint64_t ohp_case5a_loop(uint64_t iters);
extern uint64_t ohp_case5b_loop(uint64_t iters);

extern uint64_t ohp_case4a_train(uint64_t a0, uint64_t a1, uint64_t a2);
extern uint64_t
ohp_case4a_overlap(uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3, uint64_t a4, uint64_t a5);

extern uint64_t ohp_case4b_train(uint64_t a0, uint64_t a1, uint64_t a2);
extern uint64_t
ohp_case4b_overlap(uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3, uint64_t a4, uint64_t a5);

extern uint64_t ohp_case4c_train(uint64_t a0, uint64_t a1, uint64_t a2);
extern uint64_t
ohp_case4c_overlap(uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3, uint64_t a4, uint64_t a5);

extern char ohp_case1a_head[];
extern char ohp_case1a_bne[];
extern char ohp_case1b_head[];
extern char ohp_case1b_target[];
extern char ohp_case1b_bne[];
extern char ohp_case2_head[];
extern char ohp_case2_call[];
extern char ohp_case2_bne[];
extern char ohp_case3a_base[];
extern char ohp_case3a_call[];
extern char ohp_case3a_bne[];
extern char ohp_case5a_head[];
extern char ohp_case5a_pair[];
extern char ohp_case5b_head[];
extern char ohp_case5b_pair[];
extern char ohp_page_caller[];
extern char ohp_page0[];
extern char ohp_page0_span_jal[];
extern char ohp_page0_end[];
extern char ohp_page1[];
extern char ohp_page_evict[];
extern void ohp_enter_s_driver(unsigned long va_entry, unsigned long ctx_addr);
extern void ohp_m_trap_handler(void);

#define PT_ROOT 0x81000000ul
#define PT_L1 0x81001000ul
#define PT_L0_BASE 0x81002000ul
#define OHP_CTX_ADDR 0x81020000ul

#define VA_CALLER 0x00600000ul
#define VA_PAGE0 0x00602000ul
#define VA_PAGE1 0x00603000ul
#define VA_SPAN_PC (VA_PAGE0 + 0xffeul)
/*
 * Unmapping VA_PAGE1 cannot use sfence.vma here because sfence.vma also clears
 * the fast BTB, which must stay live at VA_SPAN_PC to exercise the slot-1 BTB
 * fault veto. Instead, evict VA_PAGE1 in two phases:
 *   1. EVICT_L2_PAGES (7) pages at stride 2 MiB (512 pages) all alias VA_PAGE1's
 *      L2 TLB set for any power-of-two L2TLB_SETS <= 512, guaranteeing >= 4
 *      consecutive misses to that set (evicting VA_PAGE1 under both round-robin
 *      and tree-PLRU) while keeping total L1 regions at 1 + 7 = 8 so VA_PAGE1's
 *      region stays resident in the 8-entry PTW walk cache.
 *   2. EVICT_ITLB_PAGES (16) pages inside VA_PAGE1's own 2 MiB region (L2 sets
 *      4..19) evict VA_PAGE1 from the 16-entry ITLB without touching VA_CALLER
 *      (set 0), VA_PAGE0 (set 2), VA_PAGE1 (set 3), or extra L1 regions.
 */
#define EVICT_L2_STRIDE 0x00200000ul
#define EVICT_L2_PAGES 7u
#define EVICT_ITLB_STRIDE 0x00001000ul
#define EVICT_ITLB_PAGES 16u
/* Training calls and one faulting call per attempt (cases.S, ohp_page_caller). */
#define TRAIN_ITERS 8u
#define FAULT_ATTEMPTS 2u

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_W (1ul << 2)
#define PTE_X (1ul << 3)
#define PTE_A (1ul << 6)
#define PTE_D (1ul << 7)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)
#define SATP_SV39 (8ul << 60)

struct ohp_s_ctx {
    uint64_t va_page0_entry;
    uint64_t pte_page1_ptr;
    uint64_t pte_page1_valid;
    uint64_t va_evict_base;
    uint64_t evict_count;
    uint64_t train_iters;
    uint64_t seen_faults;
    uint64_t seen_cause;
    uint64_t seen_epc;
    uint64_t seen_tval;
    uint64_t post_fault_a1;
    uint64_t post_fault_a3;
    uint64_t outer_ret_mispred;
    uint64_t exit_mcause;
    uint64_t fault_attempts;
    uint64_t va_itlb_evict_base;
    uint64_t itlb_evict_count;
    uint64_t local_target;
    uint64_t far_target;
    uint64_t calls;
    uint64_t fixed_cycles;
    uint64_t fixed_misses;
    uint64_t alternating_cycles;
    uint64_t alternating_misses;
    uint64_t local_calls;
    uint64_t far_calls;
    uint64_t jumps_back;
    uint64_t selector_cycles;
    uint64_t selector_misses;
    uint64_t selector_local;
    uint64_t selector_far;
    uint64_t selector_back;
};

_Static_assert(offsetof(struct ohp_s_ctx, va_page0_entry) == 0, "offset 0");
_Static_assert(offsetof(struct ohp_s_ctx, pte_page1_ptr) == 8, "offset 8");
_Static_assert(offsetof(struct ohp_s_ctx, pte_page1_valid) == 16, "offset 16");
_Static_assert(offsetof(struct ohp_s_ctx, va_evict_base) == 24, "offset 24");
_Static_assert(offsetof(struct ohp_s_ctx, evict_count) == 32, "offset 32");
_Static_assert(offsetof(struct ohp_s_ctx, train_iters) == 40, "offset 40");
_Static_assert(offsetof(struct ohp_s_ctx, seen_faults) == 48, "offset 48");
_Static_assert(offsetof(struct ohp_s_ctx, seen_cause) == 56, "offset 56");
_Static_assert(offsetof(struct ohp_s_ctx, seen_epc) == 64, "offset 64");
_Static_assert(offsetof(struct ohp_s_ctx, seen_tval) == 72, "offset 72");
_Static_assert(offsetof(struct ohp_s_ctx, post_fault_a1) == 80, "offset 80");
_Static_assert(offsetof(struct ohp_s_ctx, post_fault_a3) == 88, "offset 88");
_Static_assert(offsetof(struct ohp_s_ctx, outer_ret_mispred) == 96, "offset 96");
_Static_assert(offsetof(struct ohp_s_ctx, exit_mcause) == 104, "offset 104");
_Static_assert(offsetof(struct ohp_s_ctx, fault_attempts) == 112, "offset 112");
_Static_assert(offsetof(struct ohp_s_ctx, va_itlb_evict_base) == 120, "offset 120");
_Static_assert(offsetof(struct ohp_s_ctx, itlb_evict_count) == 128, "offset 128");

_Static_assert(offsetof(struct ohp_s_ctx, local_target) == 136, "offset 136");
_Static_assert(offsetof(struct ohp_s_ctx, jumps_back) == 208, "offset 208");
_Static_assert(offsetof(struct ohp_s_ctx, selector_cycles) == 216, "offset 216");
_Static_assert(offsetof(struct ohp_s_ctx, selector_back) == 248, "offset 248");

static inline uint64_t read_mhpm3(void)
{
    uint64_t v;
    __asm__ volatile("csrr %0, mhpmcounter3" : "=r"(v));
    return v;
}

static inline uint64_t read_mhpm4(void)
{
    uint64_t v;
    __asm__ volatile("csrr %0, mhpmcounter4" : "=r"(v));
    return v;
}

static inline uint64_t read_minstret(void)
{
    uint64_t v;
    __asm__ volatile("csrr %0, minstret" : "=r"(v));
    return v;
}

static void init_counters(void)
{
    unsigned long ev3 = 3ul;
    unsigned long ev4 = 4ul;
    unsigned long mcen = 0x7fful;
    __asm__ volatile("csrw 0x323, %0\n"
                     "csrw 0x324, %1\n"
                     "csrw 0x320, zero\n"
                     "csrw mcounteren, %2\n"
                     :
                     : "r"(ev3), "r"(ev4), "r"(mcen));
}

static int run_loop_case(const char *name,
                         uint64_t (*fn)(uint64_t),
                         uint64_t iters,
                         uint64_t want_ret,
                         uint64_t min_branches,
                         uint64_t max_mispreds,
                         uint64_t min_instret)
{
    /* Warm the fast BTB, bimodal, and tagged predictors at the target trip count. */
    (void) fn(iters);

    uint64_t b0 = read_mhpm3();
    uint64_t m0 = read_mhpm4();
    uint64_t i0 = read_minstret();
    uint64_t got = fn(iters);
    uint64_t db = read_mhpm3() - b0;
    uint64_t dm = read_mhpm4() - m0;
    uint64_t di = read_minstret() - i0;

    int ok =
        (got == want_ret) && (db >= min_branches) && (dm <= max_mispreds) && (di >= min_instret);
    uart_printf("%s %s: got=0x%llx br=%llu misp=%llu inst=%llu\n",
                ok ? "[PASS]" : "[FAIL]",
                name,
                (unsigned long long) got,
                (unsigned long long) db,
                (unsigned long long) dm,
                (unsigned long long) di);
    return ok;
}

static unsigned long map_va_4k(unsigned long va, unsigned long pa, unsigned long flags)
{
    volatile unsigned long *l1 = (volatile unsigned long *) PT_L1;
    unsigned long vpn1 = (va >> 21) & 0x1fful;
    unsigned long vpn0 = (va >> 12) & 0x1fful;
    unsigned long l0_pa = PT_L0_BASE + ((vpn1 - 3ul) * 0x1000ul);
    volatile unsigned long *l0 = (volatile unsigned long *) l0_pa;
    l1[vpn1] = PTE_PPN(l0_pa) | PTE_V;
    l0[vpn0] = PTE_PPN(pa) | flags;
    return (unsigned long) &l0[vpn0];
}

static int run_page_end_case(const char *name, int delegate_to_s)
{
    volatile unsigned long *root = (volatile unsigned long *) PT_ROOT;
    volatile unsigned long *l1 = (volatile unsigned long *) PT_L1;
    volatile struct ohp_s_ctx *ctx = (volatile struct ohp_s_ctx *) OHP_CTX_ADDR;

    for (unsigned i = 0; i < 512; i++) {
        root[i] = 0;
        l1[i] = 0;
    }
    for (unsigned tbl = 0; tbl < (1u + EVICT_L2_PAGES); tbl++) {
        volatile unsigned long *l0 =
            (volatile unsigned long *) (PT_L0_BASE + (unsigned long) tbl * 0x1000ul);
        for (unsigned i = 0; i < 512; i++)
            l0[i] = 0;
    }

    root[0] = PTE_PPN(PT_L1) | PTE_V;
    /* Identity-map DDR 0x8000_0000..0xbfff_ffff so S-mode accesses page tables and ctx. */
    root[2] = PTE_PPN(0x80000000ul) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;

    map_va_4k(VA_CALLER, (unsigned long) ohp_page_caller, PTE_V | PTE_R | PTE_X | PTE_A);
    map_va_4k(VA_PAGE0, (unsigned long) ohp_page0, PTE_V | PTE_R | PTE_X | PTE_A);
    unsigned long pte_p1_addr =
        map_va_4k(VA_PAGE1, (unsigned long) ohp_page1, PTE_V | PTE_R | PTE_X | PTE_A);
    unsigned long valid_p1_pte = *(volatile unsigned long *) pte_p1_addr;

    for (unsigned k = 0; k < EVICT_L2_PAGES; k++) {
        unsigned long va = VA_PAGE1 + (unsigned long) (k + 1u) * EVICT_L2_STRIDE;
        map_va_4k(va, (unsigned long) ohp_page_evict, PTE_V | PTE_R | PTE_X | PTE_A);
    }
    for (unsigned k = 0; k < EVICT_ITLB_PAGES; k++) {
        unsigned long va = VA_PAGE1 + (unsigned long) (k + 1u) * EVICT_ITLB_STRIDE;
        map_va_4k(va, (unsigned long) ohp_page_evict, PTE_V | PTE_R | PTE_X | PTE_A);
    }

    ctx->va_page0_entry = VA_PAGE0 + 0xfb0ul;
    ctx->pte_page1_ptr = pte_p1_addr;
    ctx->pte_page1_valid = valid_p1_pte;
    ctx->va_evict_base = VA_PAGE1 + EVICT_L2_STRIDE + 0x100ul;
    ctx->evict_count = EVICT_L2_PAGES;
    ctx->va_itlb_evict_base = VA_PAGE1 + EVICT_ITLB_STRIDE + 0x100ul;
    ctx->itlb_evict_count = EVICT_ITLB_PAGES;
    ctx->train_iters = TRAIN_ITERS;
    ctx->fault_attempts = FAULT_ATTEMPTS;
    ctx->seen_faults = 0u;
    ctx->seen_cause = ~0ull;
    ctx->seen_epc = ~0ull;
    ctx->seen_tval = ~0ull;
    ctx->post_fault_a1 = 0u;
    ctx->post_fault_a3 = 0u;
    ctx->outer_ret_mispred = ~0ull;
    ctx->exit_mcause = ~0ull;

    set_trap_handler(&ohp_m_trap_handler);
    unsigned long medeleg_val = delegate_to_s ? (1ul << 12) : 0ul;
    unsigned long stvec_val = VA_CALLER + 0x200ul;
    unsigned long satp_val = SATP_SV39 | (PT_ROOT >> 12);

    __asm__ volatile("csrw medeleg, %0\n"
                     "csrw stvec, %1\n"
                     "sfence.vma\n"
                     "csrw satp, %2\n"
                     "sfence.vma\n"
                     :
                     : "r"(medeleg_val), "r"(stvec_val), "r"(satp_val)
                     : "memory");

    ohp_enter_s_driver(VA_CALLER, OHP_CTX_ADDR);

    __asm__ volatile("csrw satp, zero\n"
                     "csrw medeleg, zero\n"
                     "sfence.vma\n" ::
                         : "memory");

    int ras_ok = delegate_to_s ? (ctx->outer_ret_mispred == 0u) : 1;
    /* Each call through ohp_page0 adds 1 to a1 and 11 to a3. */
    uint64_t calls = (uint64_t) FAULT_ATTEMPTS * (TRAIN_ITERS + 1u);
    int ok = (ctx->seen_faults == FAULT_ATTEMPTS) && (ctx->seen_cause == 12u) &&
             (ctx->seen_epc == VA_SPAN_PC) && (ctx->seen_tval == (VA_SPAN_PC + 2ul)) &&
             (ctx->post_fault_a1 == calls) && (ctx->post_fault_a3 == 11u * calls) &&
             (ctx->exit_mcause == 9u) && ras_ok;

    uart_printf("%s %s: faults=%llu cause=%llu epc=0x%llx tval=0x%llx "
                "a1=%llu a3=%llu ret_misp=%llu\n",
                ok ? "[PASS]" : "[FAIL]",
                name,
                (unsigned long long) ctx->seen_faults,
                (unsigned long long) ctx->seen_cause,
                (unsigned long long) ctx->seen_epc,
                (unsigned long long) ctx->seen_tval,
                (unsigned long long) ctx->post_fault_a1,
                (unsigned long long) ctx->post_fault_a3,
                (unsigned long long) ctx->outer_ret_mispred);
    return ok;
}

static int
run_overlap_case(const char *name,
                 uint64_t (*train_fn)(uint64_t, uint64_t, uint64_t),
                 uint64_t (*overlap_fn)(uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t),
                 uint64_t want_overlap)
{
    int ok = 1;
    uint64_t last_got = 0;

    for (int round = 0; round < 4; round++) {
        for (int t = 0; t < 6; t++) {
            uint64_t tr = train_fn(1u, 0u, 0u);
            if (tr != 0u)
                ok = 0;
        }
        last_got = overlap_fn(0u, 0u, 0u, 0u, 0u, 1u);
        if (last_got != want_overlap)
            ok = 0;
    }

    uart_printf("%s %s: got=0x%016llx want=0x%016llx\n",
                ok ? "[PASS]" : "[FAIL]",
                name,
                (unsigned long long) last_got,
                (unsigned long long) want_overlap);
    return ok;
}

/* Cases 6 and 7 reuse the page-end tests' DDR identity mapping and two
 * of their eviction tables for a second Sv39 subtree. */
static int run_indirect_cases(void)
{
    const unsigned long local = 0x2a00600000ul;
    const unsigned long far = 0xffffffc000600000ul;
    const unsigned long far_l1 = PT_L0_BASE + 0x1000ul;
    const unsigned long far_l0 = PT_L0_BASE + 0x2000ul;
    const unsigned long flags = PTE_V | PTE_R | PTE_X | PTE_A;
    volatile unsigned long *root = (volatile unsigned long *) PT_ROOT;
    volatile struct ohp_s_ctx *ctx = (volatile struct ohp_s_ctx *) OHP_CTX_ADDR;
    root[(local >> 30) & 511] = PTE_PPN(PT_L1) | PTE_V;
    root[(far >> 30) & 511] = PTE_PPN(far_l1) | PTE_V;
    ((volatile unsigned long *) far_l1)[(far >> 21) & 511] = PTE_PPN(far_l0) | PTE_V;
    ((volatile unsigned long *) far_l0)[0] = PTE_PPN(ohp_page1) | flags;

    const unsigned long calls = 128;
    ctx->local_target = local + 0x600;
    ctx->far_target = far + 0x600;
    ctx->calls = calls;
    ctx->fault_attempts = 0;
    ctx->exit_mcause = ~0ull;
    unsigned long satp = SATP_SV39 | (PT_ROOT >> 12);
    __asm__ volatile("csrw satp, %0\nsfence.vma" : : "r"(satp) : "memory");
    ohp_enter_s_driver(local + 0x400, OHP_CTX_ADDR);
    __asm__ volatile("csrw satp, zero\nsfence.vma" ::: "memory");

    /* A predictor restricted to the caller's region misses every far call
     * and every jump back. Count the loop branches and returns too. */
    int ok = ctx->exit_mcause == 9 && ctx->local_calls == calls / 2 &&
             ctx->far_calls == calls + calls / 2 && ctx->jumps_back == ctx->far_calls &&
             ctx->fixed_misses < calls / 2 && ctx->alternating_misses < calls / 2;
    uart_printf("%s 6 Sv39 indirect %lu calls each, fixed %lu cycles %lu misses, "
                "alternating %lu cycles %lu misses, local %lu far %lu back %lu cause %lu\n",
                ok ? "[PASS]" : "[FAIL]",
                calls,
                ctx->fixed_cycles,
                ctx->fixed_misses,
                ctx->alternating_cycles,
                ctx->alternating_misses,
                ctx->local_calls,
                ctx->far_calls,
                ctx->jumps_back,
                ctx->exit_mcause);

    /* Case 7 adds one alternating BEQ per call. It missed all 128 times
     * in one of 20 simulated random starts. Allow that one miss per call
     * on top of case 6's budget. Report when the tighter limit holds too. */
    int selector_ok = ctx->exit_mcause == 9 && ctx->selector_local == calls / 2 &&
                      ctx->selector_far == calls / 2 && ctx->selector_back == calls / 2 &&
                      ctx->selector_misses < calls + calls / 2;
    uart_printf("%s 7 alternating BEQ %lu calls, %lu cycles %lu misses, "
                "under %lu misses %s, local %lu far %lu back %lu\n",
                selector_ok ? "[PASS]" : "[FAIL]",
                calls,
                ctx->selector_cycles,
                ctx->selector_misses,
                calls / 2,
                ctx->selector_misses < calls / 2 ? "yes" : "no",
                ctx->selector_local,
                ctx->selector_far,
                ctx->selector_back);
    return ok && selector_ok;
}

static int check_pinned_layout(void)
{
    int ok = ((uintptr_t) ohp_case1a_bne - (uintptr_t) ohp_case1a_head == 0x06u) &&
             ((uintptr_t) ohp_case1b_target - (uintptr_t) ohp_case1b_head == 0x0au) &&
             ((uintptr_t) ohp_case1b_bne - (uintptr_t) ohp_case1b_head == 0x12u) &&
             ((uintptr_t) ohp_case2_call - (uintptr_t) ohp_case2_head == 0x06u) &&
             ((uintptr_t) ohp_case2_bne - (uintptr_t) ohp_case2_head == 0x0eu) &&
             ((uintptr_t) ohp_case3a_call - (uintptr_t) ohp_case3a_base == 0x1eu) &&
             ((uintptr_t) ohp_case3a_bne - (uintptr_t) ohp_case3a_base == 0x3eu) &&
             ((uintptr_t) ohp_case4a_train - (uintptr_t) ohp_case4a_overlap == 0x0au) &&
             ((uintptr_t) ohp_case4b_train - (uintptr_t) ohp_case4b_overlap == 0x0au) &&
             ((uintptr_t) ohp_case4c_train - (uintptr_t) ohp_case4c_overlap == 0x0cu) &&
             ((uintptr_t) ohp_page0_span_jal - (uintptr_t) ohp_page0 == 0xffeu) &&
             ((uintptr_t) ohp_page0_end - (uintptr_t) ohp_page0 == 0x1000u) &&
             ((uintptr_t) ohp_case5a_pair - (uintptr_t) ohp_case5a_head == 0x08u) &&
             ((uintptr_t) ohp_case5b_pair - (uintptr_t) ohp_case5b_head == 0x0cu);
    uart_printf("%s pinned alignment layout check\n", ok ? "[PASS]" : "[FAIL]");
    return ok;
}

int main(void)
{
    int all_ok = 1;

    uart_puts("\n=== Odd-Halfword Fast-BTB & Handoff Test ===\n");
    init_counters();
    all_ok &= check_pinned_layout();

    all_ok &= run_loop_case("1a odd-halfword 32b loop branch",
                            ohp_case1a_loop,
                            64u,
                            (64ull << 16) | 192ull,
                            64u,
                            8u,
                            192u);
    all_ok &= run_loop_case("1b even-to-odd 32b target + odd 32b branch",
                            ohp_case1b_loop,
                            64u,
                            (64ull << 16) | 320ull,
                            192u,
                            8u,
                            320u);
    all_ok &= run_loop_case("2 odd-halfword 32b jal ra + return",
                            ohp_case2_loop,
                            64u,
                            (64ull << 16) | 512ull,
                            192u,
                            8u,
                            384u);
    all_ok &= run_loop_case("3a cache-line-end spanning jal + bne",
                            ohp_case3a_line_end,
                            64u,
                            (64ull << 16) | 832ull,
                            192u,
                            8u,
                            832u);
    all_ok &= run_page_end_case("3b-S Sv39 page-end spanning jal fault+retry (Svvptc)", 1);
    all_ok &= run_page_end_case("3b-M Sv39 page-end spanning jal fault+retry (M-mode)", 0);
    all_ok &= run_overlap_case("4a overlapping 32b lui over compressed BTB entry",
                               ohp_case4a_train,
                               ohp_case4a_overlap,
                               0xffffffffa0190055ull);
    all_ok &= run_overlap_case("4b overlapping 32b lui over native 32b BTB entry",
                               ohp_case4b_train,
                               ohp_case4b_overlap,
                               0x0000000014630055ull);
    all_ok &= run_overlap_case("4c overlapping 32b lui over even pending BTB entry",
                               ohp_case4c_train,
                               ohp_case4c_overlap,
                               0xffffffffa0190055ull);
    /* Without TageHalfwordKey the two branches share their tagged entries, so
     * one of them can mispredict whenever their outcomes differ. */
    all_ok &= run_loop_case("5a opposite compressed branches in an even word",
                            ohp_case5a_loop,
                            64u,
                            (64ull << 16) | 1296ull,
                            176u,
                            64u,
                            464u);
    all_ok &= run_loop_case("5b opposite compressed branches in an odd word",
                            ohp_case5b_loop,
                            64u,
                            (64ull << 16) | 1296ull,
                            176u,
                            64u,
                            528u);

    all_ok &= run_indirect_cases();

    uart_puts(all_ok ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;) {
    }
}
