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
 * Directed bare-metal ISA test for Zvvm 0.9.0 tile load/store instructions
 * (vmtl.v, vmts.v, vmttl.v, vmtts.v; Zvvmtls & Zvvmttls) at VLEN 128, 256 and 512.
 *   1. Five directed reference cases (raw encoding 0x12b57107, non-natural
 *      e32/m2/VL4/LD5 walk, LD=2^62 zero-test before shift, masked v0 store
 *      legal vs masked v0 load trap, and split-page vmttl.v faulting at i=3
 *      with exact vstart and preserved registers).
 *   2. Directed geometry cases across SEW 8/16/32/64, LMUL 1/2/4/8, rs2 in
 *      {x0, x8, x11, x16}, linear-span fast paths (including 4x4/8x8 2-page
 *      crossings) and element-run paths, checked byte-for-byte against a C
 *      TileWalk oracle and cross-checked via vse32.v.
 *   3. Masking (v0.t), nonzero vstart, vl=0, and illegal-form traps.
 *   4. Uncached low BRAM (HM_TILE_RESTART fallback and element runs).
 *   5. Sv39 + Svpbmt NC + mixed cached/NC + split-page fault + sfence.vma.
 *   6. Mid-tile timer interrupt, vector context save/restore and vstart resume.
 */

#include "../vec_common/vec_test.h"

#include "mmio.h"

/* DDR scratch regions and Sv39 page-table storage. */
#define DDR_SRC 0x83100000ul
#define DDR_DST 0x83104000ul
#define DDR_VRF 0x83108000ul
#define DDR_CODE 0x8310C000ul
#define DDR_PAGE_BASE 0x83110000ul
#define PT_ROOT 0x83120000ul
#define PT_L1 0x83121000ul
#define PT_L0 0x83122000ul
#define DDR_FRAMES 0x83130000ul
#define VA_BASE 0x00400000ul

/* Low BRAM uncached scratch windows in [0x0002_0000, 0x0004_0000). */
#define BRAM_SRC 0x00029000ul
#define BRAM_DST 0x00029800ul

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_W (1ul << 2)
#define PTE_A (1ul << 6)
#define PTE_D (1ul << 7)
#define PTE_PBMT_NC (1ul << 61)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)
#define SATP_SV39 (8ul << 60)
#define MENVCFG_PBMTE (1ul << 62)

#define MSTATUS_MIE (1ul << 3)
#define MIE_MTIE (1ul << 7)
#define CAUSE_ILLEGAL 2ul
#define CAUSE_LOAD_ACCESS 5ul
#define CAUSE_LOAD_PAGE 13ul
#define INSN_RET 0x00008067u

#define TILE_WORD(store, tr, ov, vm, rs2, rs1, vd)                                                 \
    ((uint32_t) ((((ov) & 7u) << 29) | (1u << 28) | (((tr) & 1u) << 26) | (((vm) & 1u) << 25) |    \
                 (((rs2) & 31u) << 20) | (((rs1) & 31u) << 15) | (7u << 12) |                      \
                 (((vd) & 31u) << 7) | ((store) ? 0x27u : 0x07u)))

/* Whole-register transfers for inspecting VRF contents cleanly. */
#define VL8R(vd)                                                                                   \
    ((uint32_t) ((7u << 29) | (1u << 25) | (8u << 20) | (10u << 15) | ((vd) << 7) | 0x07u))
#define VS8R(vs3)                                                                                  \
    ((uint32_t) ((7u << 29) | (1u << 25) | (8u << 20) | (10u << 15) | ((vs3) << 7) | 0x27u))
#define VL1R(vd)                                                                                   \
    ((uint32_t) ((0u << 29) | (1u << 25) | (8u << 20) | (10u << 15) | ((vd) << 7) | 0x07u))
#define VS1R(vs3)                                                                                  \
    ((uint32_t) ((0u << 29) | (1u << 25) | (8u << 20) | (10u << 15) | ((vs3) << 7) | 0x27u))

static unsigned g_vlenb;
static volatile unsigned long g_cause, g_epc, g_tval, g_vstart_trap, g_traps;
static volatile unsigned long g_irq_count, g_irq_vstart, g_irq_epc;

/* Reserve 48 bytes for scalar state and 8 x 64 bytes for v8 through v15
 * at the largest VLEN. The program also runs without a compile-time VLEN. */
#define TILE_IRQ_FRAME "560"

/* Unified trap handler: handles synchronous exceptions (clears MPRV, records
 * state, skips 4-byte instruction or jumps to mscratch) and M-mode timer IRQs
 * (disarms MTIMECMP and returns to the interrupted instruction with vstart). */
__attribute__((naked, aligned(4))) static void tile_trap_handler(void)
{
    __asm__ volatile("csrw sscratch, t0\n"
                     "csrr t0, mcause\n"
                     "bltz t0, 2f\n"
                     /* Synchronous trap: clear MPRV so globals use Bare mode. */
                     "li t1, 0x20000\n"
                     "csrc mstatus, t1\n"
                     "la t1, g_traps\n"
                     "ld t2, 0(t1)\n"
                     "addi t2, t2, 1\n"
                     "sd t2, 0(t1)\n"
                     "la t1, g_cause\n"
                     "sd t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la t1, g_epc\n"
                     "sd t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la t1, g_tval\n"
                     "sd t0, 0(t1)\n"
                     "csrr t0, vstart\n"
                     "la t1, g_vstart_trap\n"
                     "sd t0, 0(t1)\n"
                     "csrr t0, mscratch\n"
                     "bnez t0, 1f\n"
                     "csrr t0, mepc\n"
                     "addi t0, t0, 4\n"
                     "1: csrw mepc, t0\n"
                     "csrr t0, sscratch\n"
                     "mret\n"
                     /* Asynchronous M-mode timer interrupt: disarm and resume. */
                     "2:\n"
                     "addi sp, sp, -" TILE_IRQ_FRAME "\n"
                     "sd t1, 0(sp)\n"
                     "sd t2, 8(sp)\n"
                     "sd t3, 16(sp)\n"
                     "li t1, 0x40000018\n" /* MTIMECMP_LO */
                     "li t2, -1\n"
                     "sw t2, 4(t1)\n" /* MTIMECMP_HI = 0xFFFFFFFF */
                     "sw t2, 0(t1)\n"
                     "la t1, g_irq_count\n"
                     "ld t2, 0(t1)\n"
                     "addi t2, t2, 1\n"
                     "sd t2, 0(t1)\n"
                     "csrr t2, vstart\n"
                     "la t1, g_irq_vstart\n"
                     "sd t2, 0(t1)\n"
                     "csrr t2, mepc\n"
                     "la t1, g_irq_epc\n"
                     "sd t2, 0(t1)\n"
                     /* Save the interrupted context before using v8..v15 for
                      * another task. Whole-register operations also see vstart. */
                     "csrr t3, vstart\n"
                     "csrw vstart, zero\n"
                     "csrr t1, vtype\n"
                     "csrr t2, vl\n"
                     "addi t0, sp, 48\n"
                     ".option push\n.option arch, +v\n"
                     "vs8r.v v8, (t0)\n"
                     /* A register-form change overwrites the alternate formats. */
                     "li t0, 19\n"
                     "vsetvl t0, zero, t0\n"
                     "vmv.v.i v8, -1\n"
                     "addi t0, sp, 48\n"
                     "vl8re8.v v8, (t0)\n"
                     "vsetvl zero, t2, t1\n"
                     ".option pop\n"
                     "csrw vstart, t3\n"
                     "ld t1, 0(sp)\n"
                     "ld t2, 8(sp)\n"
                     "ld t3, 16(sp)\n"
                     "addi sp, sp, " TILE_IRQ_FRAME "\n"
                     "csrr t0, sscratch\n"
                     "mret\n");
}

static inline void clear_traps(void)
{
    g_traps = 0;
    g_cause = ~0ul;
    g_epc = ~0ul;
    g_tval = ~0ul;
    g_vstart_trap = ~0ul;
}

static inline unsigned long setvl(unsigned long avl, unsigned long vtype)
{
    unsigned long vl;
    __asm__ volatile(".insn r 0x57, 7, 0x40, %0, %1, %2"
                     : "=r"(vl)
                     : "r"(avl), "r"(vtype)
                     : "memory");
    return vl;
}

static inline void wr_vstart(unsigned long v)
{
    __asm__ volatile("csrw vstart, %0" : : "r"(v) : "memory");
}

static inline unsigned long rd_vstart(void)
{
    unsigned long v;
    __asm__ volatile("csrr %0, vstart" : "=r"(v));
    return v;
}

static inline void load_v8_group(const uint8_t *src)
{
    register unsigned long a0_ __asm__("a0") = (unsigned long) src;
    __asm__ volatile(".word %1" : : "r"(a0_), "i"(VL8R(8u)) : "memory");
}

static inline void store_v8_group(uint8_t *dst)
{
    register unsigned long a0_ __asm__("a0") = (unsigned long) dst;
    __asm__ volatile(".word %1" : : "r"(a0_), "i"(VS8R(8u)) : "memory");
}

static inline void load_v0_group(const uint8_t *src)
{
    register unsigned long a0_ __asm__("a0") = (unsigned long) src;
    __asm__ volatile(".word %1" : : "r"(a0_), "i"(VL8R(0u)) : "memory");
}

static inline void store_v0_group(uint8_t *dst)
{
    register unsigned long a0_ __asm__("a0") = (unsigned long) dst;
    __asm__ volatile(".word %1" : : "r"(a0_), "i"(VS8R(0u)) : "memory");
}

static inline void load_v0_single(const uint8_t *src)
{
    register unsigned long a0_ __asm__("a0") = (unsigned long) src;
    __asm__ volatile(".word %1" : : "r"(a0_), "i"(VL1R(0u)) : "memory");
}

/* Execute a single 32-bit instruction with a0 = base, a1 = ld (and optional
 * x8/x16 = ld via caller stub when testing colliding rs2 register numbers). */
static void exec_insn_a0_a1(uint32_t insn, unsigned long base, unsigned long ld)
{
    volatile uint32_t *code = (volatile uint32_t *) DDR_CODE;
    code[0] = insn;
    code[1] = INSN_RET;
    __asm__ volatile("fence.i" ::: "memory");
    register unsigned long a0_ __asm__("a0") = base;
    register unsigned long a1_ __asm__("a1") = ld;
    register unsigned long t0_ __asm__("t0") = (unsigned long) code;
    __asm__ volatile("jalr ra, t0, 0"
                     :
                     : "r"(a0_), "r"(a1_), "r"(t0_)
                     : "ra", "t1", "t2", "memory");
}

/* Execute a single 32-bit instruction under Sv39 (MPRV=1, MPP=S). */
static void exec_insn_sv39(uint32_t insn, unsigned long base, unsigned long ld)
{
    volatile uint32_t *code = (volatile uint32_t *) DDR_CODE;
    code[0] = insn;
    code[1] = INSN_RET;
    __asm__ volatile("fence.i" ::: "memory");
    register unsigned long a0_ __asm__("a0") = base;
    register unsigned long a1_ __asm__("a1") = ld;
    register unsigned long t0_ __asm__("t0") = (unsigned long) code;
    __asm__ volatile("la t1, 1f\n"
                     "csrw mscratch, t1\n"
                     "li t1, 0x1800\n"
                     "csrc mstatus, t1\n"
                     "li t1, 0x0800\n"
                     "csrs mstatus, t1\n"
                     "li t1, 0x20000\n"
                     "csrs mstatus, t1\n"
                     "jalr ra, t0, 0\n"
                     "1:\n"
                     "li t1, 0x20000\n"
                     "csrc mstatus, t1\n"
                     "csrw mscratch, zero\n"
                     :
                     : "r"(a0_), "r"(a1_), "r"(t0_)
                     : "ra", "t1", "t2", "memory");
}

/* Exact C reference matching verif/models/zvvm_ref.py:TileWalk. */
static unsigned frost_lam(unsigned sew_bytes)
{
    if (sew_bytes == 1u)
        return 4u;
    if (sew_bytes == 2u)
        return 2u;
    return 1u;
}

static unsigned log2_u(unsigned x)
{
    unsigned r = 0u;
    while (x > 1u) {
        x >>= 1u;
        r++;
    }
    return r;
}

static void tile_walk_ref(int store,
                          int trans,
                          unsigned sew_bytes,
                          unsigned lmul,
                          unsigned vl,
                          unsigned vstart,
                          int vm,
                          const uint8_t *v0_mask,
                          uint64_t rs2_val,
                          uint8_t *mem_base,
                          uint8_t *vreg_base)
{
    unsigned eew_log2 = log2_u(sew_bytes);
    unsigned lam = frost_lam(sew_bytes);
    unsigned lam_log2 = log2_u(lam);
    unsigned epr = g_vlenb >> eew_log2;
    unsigned m = epr >> lam_log2;
    unsigned m_log2 = log2_u(m);
    unsigned linesize = lam * lmul;
    unsigned nat_ld = trans ? m : linesize;
    uint64_t ld = (rs2_val == 0ull) ? (uint64_t) nat_ld : rs2_val;
    uint64_t ld_bytes = ld << eew_log2;
    uint64_t elem_step = trans ? ld_bytes : (uint64_t) sew_bytes;
    uint64_t line_step = trans ? (uint64_t) sew_bytes : ld_bytes;

    unsigned e = 0u;
    unsigned line = 0u;
    uint64_t line_off = 0ull;
    uint64_t cur_off = 0ull;

    for (unsigned i = 0u; i < vl; i++) {
        int active = (i >= vstart) && (vm || ((v0_mask[i >> 3u] >> (i & 7u)) & 1u));
        if (active) {
            unsigned e_hi = e >> lam_log2;
            unsigned e_lo = e & (lam - 1u);
            unsigned reg_elem = (e_hi << (lam_log2 + m_log2)) | (line << lam_log2) | e_lo;
            unsigned vbyte = reg_elem << eew_log2;
            for (unsigned b = 0u; b < sew_bytes; b++) {
                if (store)
                    mem_base[cur_off + b] = vreg_base[vbyte + b];
                else
                    vreg_base[vbyte + b] = mem_base[cur_off + b];
            }
        }
        if (e == linesize - 1u) {
            line_off += line_step;
            cur_off = line_off;
            e = 0u;
            line++;
        } else {
            cur_off += elem_step;
            e++;
        }
    }
}

static uint8_t pat_byte(unsigned i)
{
    return (uint8_t) (0x29u + 31u * i + 7u * (i >> 4u));
}

static uint8_t seed_byte(unsigned i)
{
    /* Distinguish offsets that differ only in bit 8 of the byte index. */
    return (uint8_t) (0xC3u ^ (uint8_t) (i * 19u + 5u + 11u * (i >> 8u)));
}

static uint8_t g_vref[512];
static uint8_t g_vdump[512];
static uint8_t g_v0_buf[64];
static uint8_t g_mem_ref[4096];

/* Run one tile load or store in DDR/BRAM and compare against tile_walk_ref. */
static void check_tile_op(const char *tag,
                          int store,
                          int trans,
                          unsigned ov,
                          int vm,
                          unsigned sew_bytes,
                          unsigned lmul,
                          unsigned vl,
                          unsigned vstart,
                          uint64_t rs2_val,
                          unsigned rs2_reg,
                          unsigned long mem_addr,
                          unsigned mem_span)
{
    unsigned eew_log2 = log2_u(sew_bytes);
    unsigned lmul_code = log2_u(lmul);
    unsigned long vtype = ((unsigned long) eew_log2 << 3u) | lmul_code;
    volatile uint8_t *mem = (volatile uint8_t *) mem_addr;
    unsigned vbytes = 8u * g_vlenb;

    for (unsigned i = 0u; i < mem_span; i++) {
        uint8_t v = pat_byte(i);
        mem[i] = v;
        g_mem_ref[i] = v;
    }
    for (unsigned i = 0u; i < vbytes; i++)
        g_vref[i] = seed_byte(i);
    for (unsigned i = 0u; i < g_vlenb; i++)
        g_v0_buf[i] = (uint8_t) (0xADu ^ (i * 17u));

    load_v0_single(g_v0_buf);
    load_v8_group(g_vref);

    unsigned long got_vl = setvl(vl, vtype);
    VT_EQ(got_vl, vl, tag);
    wr_vstart(vstart);
    clear_traps();

    uint32_t insn = TILE_WORD(store, trans, ov, vm, rs2_reg, 10u, 8u);
    if (rs2_reg == 0u || rs2_reg == 11u) {
        exec_insn_a0_a1(insn, mem_addr, (unsigned long) rs2_val);
    } else if (rs2_reg == 8u) {
        /* Test rs2 = x8 (s0) colliding with whole-register lumop = 01000. */
        volatile uint32_t *code = (volatile uint32_t *) DDR_CODE;
        code[0] = insn;
        code[1] = INSN_RET;
        __asm__ volatile("fence.i" ::: "memory");
        register unsigned long a0_ __asm__("a0") = mem_addr;
        register unsigned long a1_ __asm__("a1") = (unsigned long) rs2_val;
        register unsigned long t0_ __asm__("t0") = (unsigned long) code;
        __asm__ volatile("mv t2, s0\n"
                         "mv s0, %1\n"
                         "jalr ra, %2, 0\n"
                         "mv s0, t2\n"
                         :
                         : "r"(a0_), "r"(a1_), "r"(t0_)
                         : "ra", "t2", "memory");
    } else {
        /* Test rs2 = x16 (a6) colliding with fault-only-first lumop = 10000. */
        volatile uint32_t *code = (volatile uint32_t *) DDR_CODE;
        code[0] = insn;
        code[1] = INSN_RET;
        __asm__ volatile("fence.i" ::: "memory");
        register unsigned long a0_ __asm__("a0") = mem_addr;
        register unsigned long a6_ __asm__("a6") = (unsigned long) rs2_val;
        register unsigned long t0_ __asm__("t0") = (unsigned long) code;
        __asm__ volatile("jalr ra, %2, 0" : : "r"(a0_), "r"(a6_), "r"(t0_) : "ra", "memory");
    }

    VT_EQ(g_traps, 0ul, tag);
    VT_EQ(rd_vstart(), 0ul, tag);

    uint64_t eff_rs2 = (rs2_reg == 0u) ? 0ull : rs2_val;
    tile_walk_ref(
        store, trans, sew_bytes, lmul, vl, vstart, vm, g_v0_buf, eff_rs2, g_mem_ref, g_vref);

    if (store) {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < mem_span; i++)
            bad += (mem[i] != g_mem_ref[i]);
        VT_EQ(bad, 0u, tag);
    } else {
        store_v8_group(g_vdump);
        unsigned bad = 0u;
        for (unsigned i = 0u; i < vbytes; i++)
            bad += (g_vdump[i] != g_vref[i]);
        VT_EQ(bad, 0u, tag);
    }
}

/* No fence or code patch between the four accesses. Dirty both lines
 * first so a stale load in either direction gives a different value. */
static void test_scalar_order(void)
{
    unsigned long result;
    const unsigned long value = 0xe85178e5c4b31a07ul;

    *(volatile unsigned long *) DDR_SRC = ~value;
    *(volatile unsigned long *) DDR_DST = 0ul;
    setvl(2u, 0x10ul); /* e32, m1 */
    wr_vstart(0ul);
    clear_traps();
    register unsigned long src __asm__("a0") = DDR_SRC;
    register unsigned long dst __asm__("a1") = DDR_DST;
    __asm__ volatile("sd %[data], 0(%[src])\n"
                     ".word %[load]\n"
                     ".word %[store]\n"
                     "ld %[result], 0(%[dst])"
                     : [result] "=r"(result)
                     : [data] "r"(value),
                       [src] "r"(src),
                       [dst] "r"(dst),
                       [load] "i"(TILE_WORD(0, 0, 0u, 1, 0u, 10u, 8u)),
                       [store] "i"(TILE_WORD(1, 0, 0u, 1, 0u, 11u, 8u))
                     : "memory");
    VT_EQ(g_traps, 0ul, "adjacent scalar and tile transfers");
    VT_EQ(result, value, "scalar store, tile load, tile store, scalar load");
}

/* 1. Five named reference cases from the Zvvm tile specification. */
static void test_named_cases(void)
{
    unsigned epr32 = g_vlenb / 4u;
    volatile uint8_t *src = (volatile uint8_t *) DDR_SRC;
    volatile uint8_t *dst = (volatile uint8_t *) DDR_DST;

    /* Case 1: raw encoding 0x12b57107 (vmtl.v v2, (a0), a1) e32/m2/VL8/LD8. */
    for (unsigned i = 0u; i < 512u; i++) {
        src[i] = pat_byte(i);
        g_mem_ref[i] = pat_byte(i);
    }
    for (unsigned i = 0u; i < 8u * g_vlenb; i++)
        g_vref[i] = seed_byte(i);
    load_v0_group(g_vref);
    setvl(8u, 0x11ul); /* e32, m2 */
    wr_vstart(0ul);
    clear_traps();
    {
        register unsigned long a0_ __asm__("a0") = DDR_SRC;
        register unsigned long a1_ __asm__("a1") = 8ul;
        __asm__ volatile(".word 0x12b57107" : : "r"(a0_), "r"(a1_) : "memory");
    }
    VT_EQ(g_traps, 0ul, "case1 0x12b57107 no trap");
    tile_walk_ref(0, 0, 4u, 2u, 8u, 0u, 1, g_v0_buf, 8ull, g_mem_ref, g_vref + 2u * g_vlenb);
    store_v0_group(g_vdump);
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < 8u * g_vlenb; i++)
            bad += (g_vdump[i] != g_vref[i]);
        VT_EQ(bad, 0u, "case1 0x12b57107 bytes");
    }

    /* Case 2: vmtl.v v8 at e32/m2/VL4/LD5 -> [(0,0),(4,epr),(20,1),(24,epr+1)]. */
    check_tile_op(
        "case2 vmtl e32 m2 VL4 LD5", 0, 0, 0u, 1, 4u, 2u, 4u, 0u, 5ull, 11u, DDR_SRC, 256u);

    /* Case 3: LD = 2^62 at SEW = 32 (zero-test BEFORE shift -> ld_bytes = 0). */
    check_tile_op(
        "case3 LD=2^62 vmtl m1", 0, 0, 0u, 1, 4u, 1u, epr32, 0u, 1ull << 62u, 11u, DDR_SRC, 256u);
    check_tile_op(
        "case3 LD=2^62 vmtl m2", 0, 0, 0u, 1, 4u, 2u, 4u, 0u, 1ull << 62u, 11u, DDR_SRC, 256u);
    check_tile_op(
        "case3 LD=2^62 vmttl m1", 0, 1, 0u, 1, 4u, 1u, epr32, 0u, 1ull << 62u, 11u, DDR_SRC, 256u);
    check_tile_op(
        "case3 LD=2^62 vmttl m2", 0, 1, 0u, 1, 4u, 2u, 4u, 0u, 1ull << 62u, 11u, DDR_SRC, 256u);

    /* Case 4: masked v0 store 0x10b57027 legal vs masked v0 load 0x10b57007 trap. */
    for (unsigned i = 0u; i < 512u; i++) {
        dst[i] = 0xEEu;
        g_mem_ref[i] = 0xEEu;
    }
    for (unsigned i = 0u; i < g_vlenb; i++)
        g_v0_buf[i] = (uint8_t) (0x5Au + i); /* low bits = 0101_1010 -> elements 1,3,4,6 active */
    load_v0_single(g_v0_buf);
    setvl(epr32, 0x10ul); /* e32, m1 */
    wr_vstart(0ul);
    clear_traps();
    {
        register unsigned long a0_ __asm__("a0") = DDR_DST;
        register unsigned long a1_ __asm__("a1") = 8ul;
        __asm__ volatile(".word 0x10b57027" : : "r"(a0_), "r"(a1_) : "memory");
    }
    VT_EQ(g_traps, 0ul, "case4 masked v0 store legal");
    tile_walk_ref(1, 0, 4u, 1u, epr32, 0u, 0, g_v0_buf, 8ull, g_mem_ref, g_v0_buf);
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < 512u; i++)
            bad += (dst[i] != g_mem_ref[i]);
        VT_EQ(bad, 0u, "case4 masked v0 store bytes");
    }

    clear_traps();
    wr_vstart(1ul);
    {
        register unsigned long a0_ __asm__("a0") = DDR_SRC;
        register unsigned long a1_ __asm__("a1") = 8ul;
        /* This load traps. The synchronous handler uses t1 and t2. */
        __asm__ volatile(".word 0x10b57007" : : "r"(a0_), "r"(a1_) : "t1", "t2", "memory");
    }
    VT_EQ(g_traps, 1ul, "case4 masked v0 load traps");
    VT_EQ(g_cause, CAUSE_ILLEGAL, "case4 masked v0 load cause");
    VT_EQ(g_tval, 0x10b57007ul, "case4 masked v0 load tval");
    VT_EQ(g_vstart_trap, 1ul, "case4 masked v0 load vstart preserved");
    wr_vstart(0ul);

    /* Case 5: split-page vmttl.v e32/m4 at top of DDR straddling into unmapped
     * VT_FF_END: HM_TILE_RESTART loads i=0,1,2 and faults at i=3 (vstart=3). */
    unsigned m_e32 = epr32;
    unsigned vl_c5 = 4u * m_e32;
    unsigned long base_c5 = VT_FF_END - (unsigned long) (3u * m_e32 * 4u);
    volatile uint8_t *top_ddr = (volatile uint8_t *) base_c5;
    for (unsigned i = 0u; i < 3u * m_e32 * 4u; i++)
        top_ddr[i] = pat_byte(i + 17u);
    for (unsigned i = 0u; i < 8u * g_vlenb; i++)
        g_vref[i] = seed_byte(i);
    load_v8_group(g_vref);
    setvl(vl_c5, 0x12ul); /* e32, m4 */
    wr_vstart(0ul);
    clear_traps();
    exec_insn_a0_a1(TILE_WORD(0, 1, 0u, 1, 11u, 10u, 8u), base_c5, (unsigned long) m_e32);
    VT_EQ(g_traps, 1ul, "case5 split-page vmttl traps");
    VT_EQ(g_cause, CAUSE_LOAD_ACCESS, "case5 split-page cause");
    VT_EQ(g_tval, VT_FF_END, "case5 split-page tval");
    VT_EQ(g_vstart_trap, 3ul, "case5 split-page vstart=3");
    wr_vstart(0ul);
    /* Verify elements i=0,1,2 wrote v8[0], v9[0], v10[0] and v11 is untouched. */
    store_v8_group(g_vdump);
    for (unsigned i = 0u; i < 3u; i++) {
        unsigned off = i * m_e32 * 4u;
        unsigned vbyte = i * g_vlenb;
        for (unsigned b = 0u; b < 4u; b++)
            g_vref[vbyte + b] = pat_byte(off + b + 17u);
    }
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < 8u * g_vlenb; i++)
            bad += (g_vdump[i] != g_vref[i]);
        VT_EQ(bad, 0u, "case5 split-page partial register state");
    }
}

/* 2. Directed geometry cases, linear-span fast paths, rs2 collisions, and masks/vstart. */
static void test_geometries_and_linear_spans(void)
{
    unsigned epr32 = g_vlenb / 4u;

    /* Linear-span fast paths (loads & stores, 1-page and 2-page DDR crossings). */
    check_tile_op("lin vmtl e8 m1 x0", 0, 0, 0u, 1, 1u, 1u, g_vlenb, 0u, 0ull, 0u, DDR_SRC, 256u);
    check_tile_op(
        "lin vmts e16 m1 ld=2", 1, 0, 0u, 1, 2u, 1u, g_vlenb / 2u, 0u, 2ull, 11u, DDR_DST, 256u);
    check_tile_op("lin vmtl e32 m1 2pg",
                  0,
                  0,
                  1u,
                  1,
                  4u,
                  1u,
                  epr32,
                  0u,
                  1ull,
                  11u,
                  DDR_PAGE_BASE + 0xFF8ul,
                  128u);
    check_tile_op("lin vmts e64 m1 2pg",
                  1,
                  0,
                  1u,
                  1,
                  8u,
                  1u,
                  g_vlenb / 8u,
                  0u,
                  0ull,
                  0u,
                  DDR_PAGE_BASE + 0xFF8ul,
                  128u);
    check_tile_op(
        "lin vmttl e32 m1 ld=8", 0, 1, 0u, 1, 4u, 1u, epr32, 0u, 8ull, 11u, DDR_SRC, 256u);
    check_tile_op(
        "lin vmtts e32 m1 ld=8", 1, 1, 0u, 1, 4u, 1u, epr32, 0u, 8ull, 11u, DDR_DST, 256u);
    /* Transpose a full tile across a page boundary. At VLEN 512 a
     * line has eight words and the tile has sixteen lines. */
    unsigned columns = epr32 < 8u ? epr32 : 8u;
    check_tile_op("lin vmttl full 2pg",
                  0,
                  1,
                  0u,
                  1,
                  4u,
                  columns,
                  epr32 * columns,
                  0u,
                  (uint64_t) epr32,
                  11u,
                  DDR_PAGE_BASE + 0xFE0ul,
                  512u);
    check_tile_op("lin vmtts full x0",
                  1,
                  1,
                  0u,
                  1,
                  4u,
                  columns,
                  epr32 * columns,
                  0u,
                  0ull,
                  0u,
                  DDR_DST,
                  512u);

    /* Non-linear element runs across SEW 8/16/32/64, LMUL 1/2/4/8, colliding rs2={x0,x8,x11,x16}.
     */
    check_tile_op(
        "run vmtl e8 m2 ld=5 rs2=x8", 0, 0, 3u, 1, 1u, 2u, 16u, 0u, 5ull, 8u, DDR_SRC, 512u);
    check_tile_op(
        "run vmts e8 m2 ld=11 rs2=x16", 1, 0, 0u, 1, 1u, 2u, 16u, 0u, 11ull, 16u, DDR_DST, 512u);
    check_tile_op("run vmttl e8 m1 nat", 0, 1, 3u, 1, 1u, 1u, g_vlenb, 0u, 0ull, 0u, DDR_SRC, 512u);
    check_tile_op("run vmtts e16 m2 ld=7", 1, 1, 2u, 1, 2u, 2u, 16u, 0u, 7ull, 11u, DDR_DST, 512u);
    check_tile_op("run vmtl e32 m4 ld=3", 0, 0, 0u, 1, 4u, 4u, 16u, 0u, 3ull, 8u, DDR_SRC, 512u);
    check_tile_op("run vmtts e64 m4 ld=9", 1, 1, 1u, 1, 8u, 4u, 8u, 0u, 9ull, 16u, DDR_DST, 512u);
    if (g_vlenb == 64u) {
        /* The first and last bytes exercise both halves of the nine-bit
         * register coordinate. Resume across byte 255 in the store. */
        check_tile_op("run vmttl e8 m8", 0, 1, 0u, 1, 1u, 8u, 512u, 0u, 17ull, 11u, DDR_SRC, 544u);
        check_tile_op("run vmts e8 m8", 1, 0, 0u, 1, 1u, 8u, 512u, 255u, 35ull, 11u, DDR_DST, 560u);
        check_tile_op(
            "last byte e8 m8", 0, 0, 0u, 1, 1u, 8u, 512u, 511u, 35ull, 11u, DDR_SRC, 560u);
    } else if (g_vlenb == 32u) {
        check_tile_op(
            "run vmtl e32 m8 ld=11", 0, 0, 0u, 1, 4u, 8u, 32u, 0u, 11ull, 11u, DDR_SRC, 1024u);
    } else {
        /* Each of the 32 positions reads four bytes at a spacing of LD. */
        enum { ld = 21, span = 31 * ld + 4 };
        check_tile_op(
            "run vmttl e8 m8 ld=21", 0, 1, 0u, 1, 1u, 8u, 128u, 0u, ld, 11u, DDR_SRC, span);
    }

    /* Masked (v0.t), nonzero vstart, and vl = 0. */
    check_tile_op("mask vmtl e8 m2", 0, 0, 0u, 0, 1u, 2u, 16u, 0u, 9ull, 11u, DDR_SRC, 512u);
    check_tile_op("mask vmts e32 m2", 1, 0, 0u, 0, 4u, 2u, 8u, 0u, 5ull, 11u, DDR_DST, 512u);
    check_tile_op("vstart=3 vmttl e16 m2", 0, 1, 0u, 1, 2u, 2u, 12u, 3u, 7ull, 11u, DDR_SRC, 512u);
    check_tile_op("vstart=2 vmtts e32 m2", 1, 1, 0u, 1, 4u, 2u, 8u, 2u, 5ull, 11u, DDR_DST, 512u);
    check_tile_op("vl=0 vmtl e32 m1", 0, 0, 0u, 1, 4u, 1u, 0u, 0u, 5ull, 11u, DDR_SRC, 128u);

    /* Equivalence check: vmtl.v m1 natural LD produces the exact same bytes as vle32.v. */
    volatile uint8_t *src = (volatile uint8_t *) DDR_SRC;
    volatile uint8_t *dst = (volatile uint8_t *) DDR_DST;
    for (unsigned i = 0u; i < g_vlenb; i++)
        src[i] = pat_byte(i + 3u);
    setvl(epr32, 0x10ul);
    exec_insn_a0_a1(TILE_WORD(0, 0, 0u, 1, 0u, 10u, 8u), DDR_SRC, 0ul);
    {
        register unsigned long a0_ __asm__("a0") = DDR_DST;
        __asm__ volatile(".insn r 0x27, 6, 0x01, x8, %0, x0" : : "r"(a0_) : "memory"); /* vse32.v */
    }
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < g_vlenb; i++)
            bad += (dst[i] != src[i]);
        VT_EQ(bad, 0u, "vmtl m1 == vle32 -> vse32");
    }

    /* Illegal forms trap with mcause=2 and mtval=insn. */
    static const struct {
        const char *name;
        unsigned long vtype;
        unsigned long vl;
        uint32_t insn;
    } illegals[] = {
        {"bad override e32 ov=2", 0x10ul, 4ul, TILE_WORD(0, 0, 2u, 1, 11u, 10u, 8u)},
        {"bad vl%linesize e8 m1 vl=3", 0x00ul, 3ul, TILE_WORD(0, 0, 0u, 1, 11u, 10u, 8u)},
        {"misaligned vd e32 m2 vd=9", 0x11ul, 4ul, TILE_WORD(0, 0, 0u, 1, 11u, 10u, 9u)},
        {"fractional lmul mf2", 0x17ul, 2ul, TILE_WORD(0, 0, 0u, 1, 11u, 10u, 8u)},
        {"vill=1 vmtl", 0x20ul, 0ul, TILE_WORD(0, 0, 0u, 1, 11u, 10u, 8u)},
    };
    for (unsigned k = 0u; k < sizeof(illegals) / sizeof(illegals[0]); k++) {
        setvl(illegals[k].vl, illegals[k].vtype);
        clear_traps();
        exec_insn_a0_a1(illegals[k].insn, DDR_SRC, 4ul);
        VT_EQ(g_traps, 1ul, illegals[k].name);
        VT_EQ(g_cause, CAUSE_ILLEGAL, illegals[k].name);
        VT_EQ(g_tval, (unsigned long) illegals[k].insn, illegals[k].name);
    }
}

/* 3. Uncached low BRAM (linear-shaped HM_TILE_RESTART fallback & element runs). */
static void test_uncached_bram(void)
{
    unsigned epr32 = g_vlenb / 4u;
    check_tile_op(
        "bram lin->restart vmtl m1", 0, 0, 0u, 1, 4u, 1u, epr32, 0u, 0ull, 0u, BRAM_SRC, 256u);
    check_tile_op(
        "bram lin->restart vmts m1", 1, 0, 0u, 1, 4u, 1u, epr32, 0u, 0ull, 0u, BRAM_DST, 256u);
    check_tile_op(
        "bram run vmtl e32 m2 ld=5", 0, 0, 0u, 1, 4u, 2u, 4u, 0u, 5ull, 11u, BRAM_SRC, 256u);
    check_tile_op(
        "bram run vmtts e16 m2 ld=5", 1, 1, 0u, 1, 2u, 2u, 8u, 0u, 5ull, 11u, BRAM_DST, 256u);
}

/* 4. Sv39 + Svpbmt NC + mixed cached/NC + split-page fault + sfence.vma. */
static void test_sv39_and_svpbmt(void)
{
    unsigned epr32 = g_vlenb / 4u;
    volatile unsigned long *root = (volatile unsigned long *) PT_ROOT;
    volatile unsigned long *l1 = (volatile unsigned long *) PT_L1;
    volatile unsigned long *l0 = (volatile unsigned long *) PT_L0;
    volatile uint8_t *frames = (volatile uint8_t *) DDR_FRAMES;

    for (int i = 0; i < 512; i++) {
        root[i] = 0;
        l1[i] = 0;
        l0[i] = 0;
    }
    root[0] = PTE_PPN(PT_L1) | PTE_V;
    l1[2] = PTE_PPN(PT_L0) | PTE_V; /* VA_BASE = 0x00400000 */
    /* Page 0, 1: cached DDR; Page 2: Svpbmt NC DDR; Page 3: unmapped; Page 4: cached remap */
    l0[0] = PTE_PPN(DDR_FRAMES + 0u * 4096u) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    l0[1] = PTE_PPN(DDR_FRAMES + 1u * 4096u) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    l0[2] = PTE_PPN(DDR_FRAMES + 2u * 4096u) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D | PTE_PBMT_NC;
    l0[3] = 0ul;
    l0[4] = PTE_PPN(DDR_FRAMES + 4u * 4096u) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;

    for (unsigned p = 0u; p < 5u; p++) {
        for (unsigned i = 0u; i < 256u; i++) {
            frames[p * 4096u + i] = (uint8_t) (0x10u * (p + 1u) + i);
            frames[p * 4096u + 4096u - 256u + i] = (uint8_t) (0x80u + 0x10u * p + i);
        }
    }

    __asm__ volatile("csrs menvcfg, %0" : : "r"(MENVCFG_PBMTE) : "memory");
    __asm__ volatile("fence rw, rw\n csrw satp, %0\n sfence.vma"
                     :
                     : "r"(SATP_SV39 | (PT_ROOT >> 12))
                     : "memory");

    /* 4a. Cached 2-page linear-span vmtl.v crossing Page 0 -> Page 1. */
    setvl(epr32, 0x10ul);
    wr_vstart(0ul);
    clear_traps();
    exec_insn_sv39(TILE_WORD(0, 0, 0u, 1, 0u, 10u, 8u), VA_BASE + 0xFF8ul, 0ul);
    VT_EQ(g_traps, 0ul, "sv39 2-page linear vmtl");
    store_v8_group(g_vdump);
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < g_vlenb; i++)
            bad += (g_vdump[i] != frames[0xFF8u + i]);
        VT_EQ(bad, 0u, "sv39 2-page linear vmtl bytes");
    }

    /* 4b. Mixed cached Page 1 -> Svpbmt NC Page 2 (triggers HM_TILE_RESTART). */
    clear_traps();
    exec_insn_sv39(TILE_WORD(0, 0, 0u, 1, 0u, 10u, 8u), VA_BASE + 0x1FF8ul, 0ul);
    VT_EQ(g_traps, 0ul, "sv39 mixed cached->NC vmtl");
    store_v8_group(g_vdump);
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < g_vlenb; i++)
            bad += (g_vdump[i] != frames[0x1FF8u + i]);
        VT_EQ(bad, 0u, "sv39 mixed cached->NC bytes");
    }

    /* 4c. Svpbmt NC Page 2 tile store -> verify visible in DDR Frame 2. */
    clear_traps();
    exec_insn_sv39(TILE_WORD(1, 0, 0u, 1, 0u, 10u, 8u), VA_BASE + 0x2040ul, 0ul);
    VT_EQ(g_traps, 0ul, "sv39 NC vmts");
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < g_vlenb; i++)
            bad += (frames[0x2040u + i] != g_vdump[i]);
        VT_EQ(bad, 0u, "sv39 NC vmts bytes");
    }

    /* 4d. Split-page Sv39 fault: Page 2 (NC) -> Page 3 (unmapped), vmttl e32 m4 faults at i=3! */
    unsigned vl_s5 = 4u * epr32;
    unsigned long va_s5 = VA_BASE + 0x3000ul - (unsigned long) (3u * epr32 * 4u);
    setvl(vl_s5, 0x12ul); /* e32, m4 */
    wr_vstart(0ul);
    clear_traps();
    exec_insn_sv39(TILE_WORD(0, 1, 0u, 1, 11u, 10u, 8u), va_s5, (unsigned long) epr32);
    VT_EQ(g_traps, 1ul, "sv39 split-page vmttl traps");
    VT_EQ(g_cause, CAUSE_LOAD_PAGE, "sv39 split-page cause=13");
    VT_EQ(g_tval, VA_BASE + 0x3000ul, "sv39 split-page tval");
    VT_EQ(g_vstart_trap, 3ul, "sv39 split-page vstart=3");
    wr_vstart(0ul);

    /* 4e. Remap Page 0 -> Frame 4 + sfence.vma -> tile observes Frame 4 (not stale reuse!). */
    setvl(epr32, 0x10ul);
    l0[0] = PTE_PPN(DDR_FRAMES + 4u * 4096u) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    __asm__ volatile("fence rw, rw\n sfence.vma" ::: "memory");
    clear_traps();
    exec_insn_sv39(TILE_WORD(0, 0, 0u, 1, 0u, 10u, 8u), VA_BASE, 0ul);
    VT_EQ(g_traps, 0ul, "sv39 post-sfence vmtl");
    store_v8_group(g_vdump);
    {
        unsigned bad = 0u;
        for (unsigned i = 0u; i < g_vlenb; i++)
            bad += (g_vdump[i] != frames[4u * 4096u + i]);
        VT_EQ(bad, 0u, "sv39 post-sfence bytes");
    }

    __asm__ volatile("csrw satp, zero\n sfence.vma" ::: "memory");
}

/* 5. Mid-tile CLINT timer interrupt and vstart resume. */
static void test_midtile_timer_irq(void)
{
    volatile uint8_t *src = (volatile uint8_t *) DDR_SRC;
    unsigned vl = 4u * g_vlenb; /* e8, m4: long non-linear element run */
    for (unsigned i = 0u; i < 1024u; i++) {
        src[i] = pat_byte(i + 55u);
        g_mem_ref[i] = pat_byte(i + 55u);
    }

    g_irq_count = 0;
    g_irq_vstart = 0;
    g_irq_epc = 0;
    MTIMECMP_HI = 0xFFFFFFFFu;
    MTIMECMP_LO = 0xFFFFFFFFu;
    __asm__ volatile("csrs mie, %0\n csrs mstatus, %1"
                     :
                     : "r"(MIE_MTIE), "r"(MSTATUS_MIE)
                     : "memory");

    unsigned mid_hits = 0u;
    for (unsigned iter = 0u; iter < 6u; iter++) {
        for (unsigned i = 0u; i < 8u * g_vlenb; i++)
            g_vref[i] = seed_byte(i + iter);
        load_v8_group(g_vref);
        setvl(vl, 0x0600000000000002ul); /* e8, m4, both alternate formats */
        wr_vstart(0ul);
        clear_traps();
        unsigned long before = g_irq_count;
        unsigned long pc;
        /* A board can already have ticked past the first low-word wrap. */
        uint32_t hi, now;
        do {
            hi = MTIME_HI;
            now = MTIME_LO;
        } while (hi != MTIME_HI);
        uint32_t deadline = now + (128u << iter);
        MTIMECMP_HI = 0xFFFFFFFFu;
        MTIMECMP_LO = deadline;
        MTIMECMP_HI = hi + (deadline < now);
        {
            register unsigned long a0_ __asm__("a0") = DDR_SRC;
            register unsigned long a1_ __asm__("a1") = 19ul;
            /* vmtl.v v8, (a0), a1: funct7 = 0x09 (mew=1, tr=0, vm=1), funct3 = 7, opc = 0x07 */
            __asm__ volatile("1: .insn r 0x07, 7, 0x09, x8, %1, %2\n lla %0, 1b"
                             : "=r"(pc)
                             : "r"(a0_), "r"(a1_)
                             : "memory");
        }
        MTIMECMP_HI = 0xFFFFFFFFu;
        VT_EQ(g_traps, 0ul, "midtile irq no sync trap");
        VT_EQ(rd_vstart(), 0ul, "midtile irq final vstart=0");
        VT_EQ(VT_CSR_READ(vl), vl, "midtile restored vl");
        VT_EQ(VT_CSR_READ(vtype), 0x3600000000000002ul, "midtile restored vtype");
        if (g_irq_count > before && g_irq_epc == pc && g_irq_vstart > 0ul && g_irq_vstart < vl)
            mid_hits++;

        tile_walk_ref(0, 0, 1u, 4u, vl, 0u, 1, g_v0_buf, 19ull, g_mem_ref, g_vref);
        store_v8_group(g_vdump);
        unsigned bad = 0u;
        for (unsigned i = 0u; i < 8u * g_vlenb; i++)
            bad += (g_vdump[i] != g_vref[i]);
        VT_EQ(bad, 0u, "midtile irq resumed bytes");
    }

    __asm__ volatile("csrc mstatus, %0\n csrc mie, %1"
                     :
                     : "r"(MSTATUS_MIE), "r"(MIE_MTIE)
                     : "memory");
    VT_EQ(g_irq_count > 0ul, 1, "timer irq delivered during tile loop");
    VT_EQ(mid_hits > 0u, 1, "timer interrupted a partially complete tile");
}

int main(void)
{
    vt_enable_vector();
    __asm__ volatile("csrw mtvec, %0\n csrw mscratch, zero" : : "r"(tile_trap_handler));

    g_vlenb = (unsigned) VT_CSR_READ(vlenb);
#ifdef VEC_VLEN
    VT_EQ(g_vlenb, (unsigned) (VEC_VLEN / 8u), "configured VLEN");
#endif
    VT_EQ(g_vlenb == 16u || g_vlenb == 32u || g_vlenb == 64u, 1, "VLEN 128/256/512");

    /* Confirm Zvvm vtype lambda field is active (implied by FROST_VECTOR_ZVVM_TILE=1). */
    setvl(4u, 0x10ul);
    VT_EQ((VT_CSR_READ(vtype) >> 60) & 7ul, 1ul, "zvvm e32 lambda code == 1");
    setvl(4u, 0x00ul);
    VT_EQ((VT_CSR_READ(vtype) >> 60) & 7ul, 3ul, "zvvm e8 lambda code == 3");

    test_scalar_order();
    test_named_cases();
    test_geometries_and_linear_spans();
    test_uncached_bram();
    test_sv39_and_svpbmt();
    test_midtile_timer_irq();

    return vt_finish("vec_tile_lsu_test");
}
