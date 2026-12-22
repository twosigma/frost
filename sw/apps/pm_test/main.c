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

/*
 * Ssnpm (pointer masking for U-mode, senvcfg.PMM bits 33:32) directed test.
 *
 * With PMM = 10 (PMLEN 7) or 11 (PMLEN 16), every explicit U-mode data access
 * ignores the top PMLEN address bits: under Sv39 they become the sign
 * extension of bit 63-PMLEN, under Bare zeros. Scalar data cases cover
 * U-mode itself (mret into U, ecall back) and M with MPRV and MPP = U,
 * where effective data privilege U also selects senvcfg.PMM.
 *
 *   A  PMM WARL: 00, 10 and 11 read back; the reserved 01 keeps the old value.
 *   B  For each PMLEN, under Sv39 (low and upper-half pages) and Bare, over
 *      DDR and low BRAM: ld/sd/amoadd/lr+sc/cbo.zero with tagged pointers;
 *      a store through one tag and a load through another (back to back,
 *      and with the store's base late behind a divide); LR through one tag
 *      and SC through another.
 *   C  Faults after masking: a pointer non-canonical in the unmasked bits is
 *      a page fault (Sv39) or access fault (Bare), and a misaligned BRAM
 *      access a misaligned fault; xtval is the transformed address. PMLEN 7 leaves
 *      bits 56:48 unmasked.
 *   D  No masking for S (MPRV, MPP = S) and M (Bare), with MXR set, with
 *      PMM = 00, or for instruction fetch: the tagged pointer faults and
 *      xtval is the untransformed address.
 *   E  Instruction offsets cross the kept-field sign boundary and wrap to
 *      low BRAM, including compressed and FP accesses.
 *   F  Split page accesses, upper-part faults, distinct kept addresses and
 *      tagged cache-block management operations.
 *   G  Consecutive PMM, MPRV, MXR and SUM changes around loads and stores
 *      while timer interrupts arrive; SRET into U applies its masking mode.
 *   H  Tagged Svpbmt NC/IO loads, stores, cache-block operations and atomic
 *      faults use the transformed VA and preserve the cached backing data.
 *   I  Actual S-mode execution ignores PMM; delegated U faults write the
 *      transformed address to stval.
 *   J  Tagged U/MPRV-U accesses to read-only and supervisor-only leaves
 *      report permission faults at the transformed VA.
 *   K  A timer interrupt in genuine U mode returns to tagged stores/loads;
 *      the simulation monitor requires stores queued while it is pending.
 *   L  Vector loads and stores through tagged pointers, run only when misa.V
 *      is set. vle64.v and vse64.v stay on one page and straddle a page
 *      boundary; vlse64.v, vluxei32.v and vle32ff.v address each element.
 *      Under Sv39 (both halves) and Bare, in U and with MPRV: the data is
 *      correct through two different tags, a fault on the second page or on
 *      one element reports vstart and the transformed address in mtval (and
 *      in stval when delegated), and vle32ff.v trims vl at a faulting
 *      element without a trap. Without misa.V the section is skipped, and a
 *      build with VEC_VLEN set requires misa.V and that VLEN.
 */

#include <stdint.h>

#include "csr.h"
#include "trap.h"
#include "uart.h"

#define CSR_SENVCFG 0x10A
#define CSR_MENVCFG 0x30A
#define ENVCFG_PBMTE (1ul << 62)
#define ENVCFG_CBZE (1ul << 7)
#define ENVCFG_CBO (ENVCFG_CBZE | (1ul << 6) | (3ul << 4))
#define PMM_SHIFT 32
#define PMM_MASK (3ul << PMM_SHIFT)
#define PMM_OFF 0ul
#define PMM_7 2ul
#define PMM_16 3ul

#define CAUSE_FETCH_ACCESS 1ul
#define CAUSE_LOAD_MISALIGN 4ul
#define CAUSE_LOAD_ACCESS 5ul
#define CAUSE_STORE_MISALIGN 6ul
#define CAUSE_STORE_ACCESS 7ul
#define CAUSE_ECALL_U 8ul
#define CAUSE_ECALL_S 9ul
#define CAUSE_FETCH_PAGE 12ul
#define CAUSE_LOAD_PAGE 13ul
#define CAUSE_STORE_PAGE 15ul
#define NO_TRAP (~0ul)

#define MSTATUS_MPRV (1ul << 17)
#define MSTATUS_MXR (1ul << 19)

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_W (1ul << 2)
#define PTE_X (1ul << 3)
#define PTE_U (1ul << 4)
#define PTE_A (1ul << 6)
#define PTE_D (1ul << 7)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)
#define SATP_SV39 (8ul << 60)
#define URWAD (PTE_V | PTE_R | PTE_W | PTE_U | PTE_A | PTE_D)

/* Sv39 tables in cached DDR, clear of the program image. */
#define PT_ROOT 0x81000000ul
#define PT_L1 0x81001000ul
#define PT_L1_UP 0x81002000ul
#define PT_L0 0x81003000ul
#define FRAME(n) (0x81100000ul + ((unsigned long) (n) << 12))
/* Low VA window 0x400000 (root[0] -> l1[2] -> l0) and its upper-half twin
 * 0xFFFFFFFFC0400000 (root[511] -> l1_up[2] -> l0). l0[0..3] map DDR frames
 * 0..3, l0[4] the BRAM page, l0[6] frame 2 with l0[7] unmapped, and
 * l0[8..9] NC/IO aliases of frame 0, l0[10..11] read-only and supervisor-only
 * views of frame 3, and l0[12..13] a writable page (frame 4) followed by a
 * read-only one (frame 5). */
#define VA_LO 0x00400000ul
#define VA_UP 0xFFFFFFFFC0400000ul
#define PG_BRAM 4
#define PG_NC 8
#define PG_IO 9
#define PG_RO 10
#define PG_S_ONLY 11
#define PG_W 12
#define PG_W_RO 13

enum kind {
    K_LD,
    K_SD,
    K_AMO,
    K_LR,
    K_SC,
    K_CBOZ,
    K_LW,
    K_SW,
    K_LD_POS,
    K_LD_NEG,
    K_SD_POS,
    K_SD_NEG,
    K_CLD,
    K_CSD,
    K_FLD,
    K_FSD,
    K_CLEAN,
    K_FLUSH,
    K_INVAL,
    K_VLE64,
    K_VSE64,
    K_VLSE64,
    K_VLUXEI32,
    K_VLE32FF
};
static const char *const kind_name[] = {
    "ld",        "sd",      "amoadd",  "lr",       "sc",         "cbo.zero",
    "lw",        "sw",      "ld+16",   "ld-16",    "sd+16",      "sd-16",
    "c.ld",      "c.sd",    "fld",     "fsd",      "cbo.clean",  "cbo.flush",
    "cbo.inval", "vle64.v", "vse64.v", "vlse64.v", "vluxei32.v", "vle32ff.v"};

/* Actual U/S execution, MPRV with MPP = U/S, or plain M execution. */
enum how { H_U = 0, H_MPRV_U = 1, H_MPRV_S = 2, H_M = 3, H_S = 4 };
static const char *const how_name[] = {"U", "mprv-U", "mprv-S", "M", "S"};

static volatile unsigned long g_cause;
static volatile unsigned long g_tval;

/* The stack stays in low BRAM in both link configurations. */
static volatile uint64_t *g_bram_page;

__attribute__((naked, aligned(4))) static void pm_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "la   t1, g_cause\n"
                     "ld   t2, 0(t1)\n"
                     "li   t3, -1\n"
                     "bne  t2, t3, 2f\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la   t1, g_tval\n"
                     "sd   t0, 0(t1)\n"
                     "2:\n"
                     "csrr t0, mscratch\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n"
                     "csrs mstatus, t0\n"
                     "mret\n");
}

/*
 * One data access at va. In U/S the access runs after an mret and ends
 * with an ecall (cause 8/9, recorded as success). With MPRV the M-mode access
 * takes MPP's privilege. Returns the loaded value (LD/LW/AMO/LR) or the SC
 * result; g_cause is NO_TRAP for a successful access.
 */
static unsigned long access(int how, int kind, unsigned long va, unsigned long val)
{
    unsigned long out = 0;
    unsigned long mpp = (how == H_MPRV_S || how == H_S) ? 0x0800ul : 0ul;
    unsigned long mprv = (how == H_MPRV_U || how == H_MPRV_S) ? MSTATUS_MPRV : 0ul;
    unsigned long to_lower = (how == H_U || how == H_S);
    g_cause = NO_TRAP;
    g_tval = NO_TRAP;
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x1800\n"
                     "csrc mstatus, t0\n"
                     "csrs mstatus, %[mpp]\n"
                     "csrs mstatus, %[mprv]\n"
                     "beqz %[to_lower], 3f\n"
                     "la   t0, 3f\n"
                     "csrw mepc, t0\n"
                     "mret\n"
                     "3:\n"
                     "li   t2, 1\n"
                     "beq  %[k], t2, 11f\n"
                     "li   t2, 2\n"
                     "beq  %[k], t2, 12f\n"
                     "li   t2, 3\n"
                     "beq  %[k], t2, 13f\n"
                     "li   t2, 4\n"
                     "beq  %[k], t2, 14f\n"
                     "li   t2, 5\n"
                     "beq  %[k], t2, 15f\n"
                     "li   t2, 6\n"
                     "beq  %[k], t2, 16f\n"
                     "li   t2, 7\n"
                     "beq  %[k], t2, 17f\n"
                     "li   t2, 8\n"
                     "beq  %[k], t2, 18f\n"
                     "li   t2, 9\n"
                     "beq  %[k], t2, 19f\n"
                     "li   t2, 10\n"
                     "beq  %[k], t2, 20f\n"
                     "li   t2, 11\n"
                     "beq  %[k], t2, 21f\n"
                     "li   t2, 12\n"
                     "beq  %[k], t2, 22f\n"
                     "li   t2, 13\n"
                     "beq  %[k], t2, 23f\n"
                     "li   t2, 14\n"
                     "beq  %[k], t2, 24f\n"
                     "li   t2, 15\n"
                     "beq  %[k], t2, 25f\n"
                     "li   t2, 16\n"
                     "beq  %[k], t2, 26f\n"
                     "li   t2, 17\n"
                     "beq  %[k], t2, 27f\n"
                     "li   t2, 18\n"
                     "beq  %[k], t2, 28f\n"
                     "ld   %[out], 0(%[va])\n"
                     "j    4f\n"
                     "11: sd %[val], 0(%[va])\n"
                     "j    4f\n"
                     "12: amoadd.d %[out], %[val], (%[va])\n"
                     "j    4f\n"
                     "13: lr.d %[out], (%[va])\n"
                     "j    4f\n"
                     "14: sc.d %[out], %[val], (%[va])\n"
                     "j    4f\n"
                     "15: .insn i 0x0F, 2, x0, %[va], 4\n"
                     "j    4f\n"
                     "16: lw %[out], 0(%[va])\n"
                     "j    4f\n"
                     "17: sw %[val], 0(%[va])\n"
                     "j    4f\n"
                     "18: ld %[out], 16(%[va])\n"
                     "j    4f\n"
                     "19: ld %[out], -16(%[va])\n"
                     "j    4f\n"
                     "20: sd %[val], 16(%[va])\n"
                     "j    4f\n"
                     "21: sd %[val], -16(%[va])\n"
                     "j    4f\n"
                     "22: mv a4, %[va]\n"
                     ".option push\n .option rvc\n c.ld a5, 16(a4)\n .option pop\n"
                     "mv %[out], a5\n"
                     "j    4f\n"
                     "23: mv a4, %[va]\n"
                     "mv a5, %[val]\n"
                     ".option push\n .option rvc\n c.sd a5, 16(a4)\n .option pop\n"
                     "j    4f\n"
                     "24: fld ft0, 16(%[va])\n"
                     "fmv.x.d %[out], ft0\n"
                     "j    4f\n"
                     "25: fmv.d.x ft0, %[val]\n"
                     "fsd ft0, 16(%[va])\n"
                     "j    4f\n"
                     "26: .insn i 0x0F, 2, x0, %[va], 1\n"
                     "j    4f\n"
                     "27: .insn i 0x0F, 2, x0, %[va], 2\n"
                     "j    4f\n"
                     "28: .insn i 0x0F, 2, x0, %[va], 0\n"
                     "4:\n"
                     "bnez %[to_lower], 6f\n"
                     "1:\n"
                     "csrc mstatus, %[mprv]\n"
                     "j    7f\n"
                     "6: ecall\n"
                     "7:\n"
                     : [out] "+&r"(out)
                     : [va] "r"(va),
                       [val] "r"(val),
                       [k] "r"((unsigned long) kind),
                       [mpp] "r"(mpp),
                       [mprv] "r"(mprv),
                       [to_lower] "r"(to_lower)
                     : "t0", "t1", "t2", "t3", "a4", "a5", "ft0", "memory");
    if ((how == H_U && g_cause == CAUSE_ECALL_U) || (how == H_S && g_cause == CAUSE_ECALL_S)) {
        g_cause = NO_TRAP;
        g_tval = NO_TRAP;
    }
    return out;
}

/*
 * A store through st_va, then a load through ld_va, in one privilege window.
 * With late set, the store's base waits for a divide, so the younger load
 * issues first and must be ordered behind the store when the store's
 * transformed address resolves.
 */
static unsigned long
store_load(int how, unsigned long st_va, unsigned long ld_va, unsigned long val, int late)
{
    unsigned long out = 0;
    unsigned long mprv = (how == H_MPRV_U) ? MSTATUS_MPRV : 0ul;
    unsigned long to_u = (how == H_U);
    unsigned long q2 = ~0ul / 9ul;
    g_cause = NO_TRAP;
    g_tval = NO_TRAP;
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x1800\n"
                     "csrc mstatus, t0\n"
                     "csrs mstatus, %[mprv]\n"
                     "beqz %[to_u], 3f\n"
                     "la   t0, 3f\n"
                     "csrw mepc, t0\n"
                     "mret\n"
                     "3:\n"
                     "mv   t1, %[st]\n"
                     "beqz %[late], 5f\n"
                     "li   t2, -1\n"
                     "li   t3, 3\n"
                     "divu t2, t2, t3\n"
                     "divu t2, t2, t3\n"
                     "xor  t2, t2, %[q2]\n"
                     "xor  t1, %[st], t2\n"
                     "5:\n"
                     "sd   %[val], 0(t1)\n"
                     "ld   %[out], 0(%[ld])\n"
                     "bnez %[to_u], 6f\n"
                     "1:\n"
                     "csrc mstatus, %[mprv]\n"
                     "j    7f\n"
                     "6: ecall\n"
                     "7:\n"
                     : [out] "+&r"(out)
                     : [st] "r"(st_va),
                       [ld] "r"(ld_va),
                       [val] "r"(val),
                       [late] "r"((unsigned long) late),
                       [q2] "r"(q2),
                       [mprv] "r"(mprv),
                       [to_u] "r"(to_u)
                     : "t0", "t1", "t2", "t3", "memory");
    if (to_u && g_cause == CAUSE_ECALL_U) {
        g_cause = NO_TRAP;
        g_tval = NO_TRAP;
    }
    return out;
}

/* LR through one pointer, SC through another, in one privilege window. */
static unsigned long
lr_sc(int how, unsigned long lr_va, unsigned long sc_va, unsigned long val, unsigned long *loaded)
{
    unsigned long out = 0, ld = 0;
    unsigned long mprv = (how == H_MPRV_U) ? MSTATUS_MPRV : 0ul;
    unsigned long to_u = (how == H_U);
    g_cause = NO_TRAP;
    g_tval = NO_TRAP;
    __asm__ volatile(
        "la   t0, 1f\n"
        "csrw mscratch, t0\n"
        "li   t0, 0x1800\n"
        "csrc mstatus, t0\n"
        "csrs mstatus, %[mprv]\n"
        "beqz %[to_u], 3f\n"
        "la   t0, 3f\n"
        "csrw mepc, t0\n"
        "mret\n"
        "3:\n"
        "lr.d %[ld], (%[a])\n"
        "sc.d %[out], %[val], (%[b])\n"
        "bnez %[to_u], 6f\n"
        "1:\n"
        "csrc mstatus, %[mprv]\n"
        "j    7f\n"
        "6: ecall\n"
        "7:\n"
        : [out] "+&r"(out), [ld] "+&r"(ld)
        : [a] "r"(lr_va), [b] "r"(sc_va), [val] "r"(val), [mprv] "r"(mprv), [to_u] "r"(to_u)
        : "t0", "t1", "t2", "t3", "memory");
    if (to_u && g_cause == CAUSE_ECALL_U) {
        g_cause = NO_TRAP;
        g_tval = NO_TRAP;
    }
    *loaded = ld;
    return out;
}

/* Enter U at a (possibly tagged) PC; the fetch fault returns here. */
static void fetch_u(unsigned long pc)
{
    g_cause = NO_TRAP;
    g_tval = NO_TRAP;
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x1800\n"
                     "csrc mstatus, t0\n"
                     "csrw mepc, %0\n"
                     "mret\n"
                     "1:\n"
                     :
                     : "r"(pc)
                     : "t0", "t1", "t2", "t3", "memory");
}

static int g_fails;
static int g_passes;

/* Failures print in full; passes are counted and summarised per section, so
 * the UART does not dominate the simulation time. */
static void report(int ok, const char *name, int how, int kind, unsigned long va)
{
    if (ok) {
        g_passes++;
        return;
    }
    g_fails++;
    uart_puts("[FAIL] ");
    uart_puts(name);
    uart_puts(" ");
    uart_puts(how >= 0 ? how_name[how] : "-");
    uart_puts(" ");
    uart_puts(kind >= 0 ? kind_name[kind] : "-");
    uart_printf(" va=0x%016lx cause=0x%lx tval=0x%lx\r\n", va, g_cause, g_tval);
}

static int expect_trap(
    const char *name, int how, int kind, unsigned long va, unsigned long cause, unsigned long tval)
{
    int ok = g_cause == cause && (cause == NO_TRAP || g_tval == tval);
    report(ok, name, how, kind, va);
    if (!ok)
        uart_printf("  want cause=0x%lx tval=0x%016lx\r\n", cause, tval);
    return ok;
}

static int expect_value(
    const char *name, int how, int kind, unsigned long va, unsigned long got, unsigned long want)
{
    int ok = g_cause == NO_TRAP && got == want;
    report(ok, name, how, kind, va);
    if (!ok)
        uart_printf("  got 0x%016lx want 0x%016lx\r\n", got, want);
    return ok;
}

static unsigned long senvcfg_read(void)
{
    unsigned long v;
    __asm__ volatile("csrr %0, 0x10A" : "=r"(v));
    return v;
}

static void senvcfg_write(unsigned long v)
{
    __asm__ volatile("csrw 0x10A, %0" ::"r"(v) : "memory");
}

static void set_pmm(unsigned long pmm)
{
    senvcfg_write(ENVCFG_CBO | (pmm << PMM_SHIFT));
}

static volatile unsigned long *const root = (volatile unsigned long *) PT_ROOT;
static volatile unsigned long *const l1 = (volatile unsigned long *) PT_L1;
static volatile unsigned long *const l1_up = (volatile unsigned long *) PT_L1_UP;
static volatile unsigned long *const l0 = (volatile unsigned long *) PT_L0;

static void build_tables(void)
{
    for (int i = 0; i < 512; i++) {
        root[i] = 0;
        l1[i] = 0;
        l1_up[i] = 0;
        l0[i] = 0;
    }
    root[0] = PTE_PPN(PT_L1) | PTE_V;
    /* Identity-map the DDR program for MEM_CONFIG=ddr. */
    root[2] = PTE_PPN(0x80000000ul) | URWAD | PTE_X;
    root[511] = PTE_PPN(PT_L1_UP) | PTE_V;
    /* Low 2 MiB: identity, U, RWX, so U-mode runs the program from BRAM. */
    l1[0] = PTE_PPN(0) | URWAD | PTE_X;
    l1[2] = PTE_PPN(PT_L0) | PTE_V;
    l1_up[2] = PTE_PPN(PT_L0) | PTE_V;
    for (int i = 0; i < 4; i++)
        l0[i] = PTE_PPN(FRAME(i)) | URWAD;
    l0[PG_BRAM] = PTE_PPN(g_bram_page) | URWAD;
    /* A cached lower page followed by an unmapped page for split faults. */
    l0[6] = PTE_PPN(FRAME(2)) | URWAD;
    l0[PG_NC] = PTE_PPN(FRAME(0)) | URWAD | (1ul << 61);
    l0[PG_IO] = PTE_PPN(FRAME(0)) | URWAD | (2ul << 61);
    l0[PG_RO] = PTE_PPN(FRAME(3)) | (URWAD & ~PTE_W);
    l0[PG_S_ONLY] = PTE_PPN(FRAME(3)) | (URWAD & ~PTE_U);
    l0[PG_W] = PTE_PPN(FRAME(4)) | URWAD;
    l0[PG_W_RO] = PTE_PPN(FRAME(5)) | (URWAD & ~PTE_W);
    __asm__ volatile("fence rw, rw" ::: "memory");
}

/* Put tag t in the top pmlen bits of va. */
static unsigned long tag(unsigned long va, int pmlen, unsigned long t)
{
    unsigned long keep = ~0ul >> pmlen;
    return (va & keep) | (t << (64 - pmlen));
}

/* The ignore transformation: sign extension (virt) or zero extension. */
static unsigned long xform(unsigned long a, int pmlen, int virt)
{
    unsigned long keep = ~0ul >> pmlen;
    unsigned long top = (a >> (63 - pmlen)) & 1ul;
    return (a & keep) | ((virt && top) ? ~keep : 0ul);
}

/*
 * Section B for one PMLEN, translation mode and window. base is the address
 * the window's backing word is at (a VA under Sv39, a PA under Bare); mem is
 * the M-mode (untranslated) pointer to the same word.
 */
static void
tagged_accesses(const char *name, int pmlen, int virt, unsigned long base, volatile uint64_t *mem)
{
    const unsigned long tags[4] = {0x5Aul, 0x7Ful, 0x01ul, 0x2Cul};
    for (int how = H_U; how <= H_MPRV_U; how++) {
        for (int i = 0; i < 4; i++) {
            unsigned long t = tags[i] & ((1ul << pmlen) - 1);
            unsigned long t2 = (tags[(i + 1) & 3] ^ 0x15ul) & ((1ul << pmlen) - 1);
            unsigned long off = (unsigned long) i * 0x48ul;
            unsigned long va = tag(base + off, pmlen, t);
            unsigned long va2 = tag(base + off, pmlen, t2);
            unsigned long seed = 0x0123456789ABCDEFul ^ ((unsigned long) pmlen << 40) ^
                                 ((unsigned long) how << 32) ^ off;
            volatile uint64_t *word = mem + off / 8;

            *word = seed;
            expect_value(name, how, K_LD, va, access(how, K_LD, va, 0), seed);
            access(how, K_SD, va, ~seed);
            expect_value(name, how, K_SD, va, *word, ~seed);
            expect_value(name,
                         how,
                         K_LW,
                         va2,
                         access(how, K_LW, va2, 0),
                         (unsigned long) (long) (int) (uint32_t) ~seed);
            access(how, K_SW, va2 + 4, 0x13579BDFul);
            expect_value(name, how, K_SW, va2 + 4, *word >> 32, 0x13579BDFul);
            *word = 40;
            expect_value(name, how, K_AMO, va, access(how, K_AMO, va, 2), 40);
            expect_value(name, how, K_AMO, va, *word, 42);

            /* Store through one tag, load through another: forwarding, and
             * ordering when the store's base arrives late. */
            expect_value(
                "B st-ld-forward", how, K_LD, va2, store_load(how, va, va2, seed + 1, 0), seed + 1);
            expect_value(
                "B st-ld-late", how, K_LD, va2, store_load(how, va2, va, seed + 2, 1), seed + 2);
            expect_value("B st-ld-untagged",
                         how,
                         K_LD,
                         base + off,
                         store_load(how, va, base + off, seed + 3, 1),
                         seed + 3);

            /* LR through one tag, SC through another: the same reservation. */
            {
                unsigned long loaded = 0;
                *word = 77;
                unsigned long sc = lr_sc(how, va, va2, 78, &loaded);
                expect_value("B lr-sc", how, K_SC, va2, (sc << 8) | loaded, 77);
                expect_value("B lr-sc-mem", how, K_SC, va2, *word, 78);
            }
        }
        /* cbo.zero through a tagged pointer zeroes the 64-byte block. */
        {
            unsigned long blk = base + 0x100;
            volatile uint64_t *bw = mem + 0x100 / 8;
            for (int j = 0; j < 8; j++)
                bw[j] = 0xFFFFul + (unsigned long) j;
            unsigned long va = tag(blk + 0x18, pmlen, 0x3ul);
            access(how, K_CBOZ, va, 0);
            unsigned long any = 0;
            for (int j = 0; j < 8; j++)
                any |= bw[j];
            expect_value("B cbo.zero", how, K_CBOZ, va, any, 0);
        }
        (void) virt;
    }
}

/* Section C: faults after masking report the transformed address. */
static void
masked_faults(const char *name, int pmlen, int virt, unsigned long base, unsigned long mis_base)
{
    for (int how = H_U; how <= H_MPRV_U; how++) {
        /* Bit 63-pmlen set over a low address: under Sv39 the transform fills
         * the top with ones, leaving bits 62-pmlen..38 zero; under Bare the
         * address lies above the physical map. */
        unsigned long bad = tag(base, pmlen, 0x55ul & ((1ul << pmlen) - 1)) | (1ul << (63 - pmlen));
        unsigned long cause_ld = virt ? CAUSE_LOAD_PAGE : CAUSE_LOAD_ACCESS;
        unsigned long cause_st = virt ? CAUSE_STORE_PAGE : CAUSE_STORE_ACCESS;
        access(how, K_LD, bad + 8, 0);
        expect_trap(name, how, K_LD, bad + 8, cause_ld, xform(bad + 8, pmlen, virt));
        access(how, K_SD, bad + 16, 1);
        expect_trap(name, how, K_SD, bad + 16, cause_st, xform(bad + 16, pmlen, virt));
        access(how, K_AMO, bad + 24, 1);
        expect_trap(name, how, K_AMO, bad + 24, cause_st, xform(bad + 24, pmlen, virt));
        access(how, K_CBOZ, bad + 64, 0);
        expect_trap(name, how, K_CBOZ, bad + 64, cause_st, xform(bad + 64, pmlen, virt));
        /* A misaligned access through a tagged pointer. Low BRAM keeps the
         * address-misaligned exception under MISALIGNED_HW too. */
        unsigned long mis = tag(mis_base + 0x203, pmlen, 0x6Bul & ((1ul << pmlen) - 1));
        access(how, K_LD, mis, 0);
        expect_trap(name, how, K_LD, mis, CAUSE_LOAD_MISALIGN, xform(mis, pmlen, virt));
        access(how, K_SD, mis, 0);
        expect_trap(name, how, K_SD, mis, CAUSE_STORE_MISALIGN, xform(mis, pmlen, virt));
        /* Under PMLEN 7, bits 56:48 stay address bits. */
        if (pmlen == 7) {
            unsigned long mid = tag(base, 7, 0x22ul) | (0x5Aul << 48);
            access(how, K_LD, mid, 0);
            expect_trap(name, how, K_LD, mid, cause_ld, xform(mid, 7, virt));
        }
    }
}

/* Section D: the same tagged pointer without masking faults with tval = the
 * untransformed address. */
static void unmasked(const char *name, int virt, unsigned long base, unsigned long mbase)
{
    unsigned long va = tag(base, 7, 0x41ul);
    unsigned long cause_ld = virt ? CAUSE_LOAD_PAGE : CAUSE_LOAD_ACCESS;
    if (virt) {
        access(H_MPRV_S, K_LD, va, 0);
        expect_trap(name, H_MPRV_S, K_LD, va, CAUSE_LOAD_PAGE, va);
    }
    /* M without MPRV: untranslated, never masked. */
    unsigned long mva = tag(mbase, 7, 0x41ul);
    access(H_M, K_LD, mva, 0);
    expect_trap(name, H_M, K_LD, mva, CAUSE_LOAD_ACCESS, mva);
    /* MXR set: masking is off for U (both in U and through MPRV). */
    __asm__ volatile("csrs mstatus, %0" ::"r"(MSTATUS_MXR));
    access(H_U, K_LD, va, 0);
    expect_trap(name, H_U, K_LD, va, cause_ld, va);
    access(H_MPRV_U, K_SD, va, 0);
    expect_trap(name, H_MPRV_U, K_SD, va, virt ? CAUSE_STORE_PAGE : CAUSE_STORE_ACCESS, va);
    __asm__ volatile("csrc mstatus, %0" ::"r"(MSTATUS_MXR));
}

/* The offset is in the instruction, so the retained-field carry occurs in
 * the AGU rather than in a preceding integer add. */
static void boundary_accesses(int pmlen, int virt)
{
    unsigned long sign = 1ul << (63 - pmlen);
    unsigned long keep = ~0ul >> pmlen;
    for (int how = H_U; how <= H_MPRV_U; how++) {
        for (int negative = 0; negative < 2; negative++) {
            for (int mis = 0; mis < 2; mis++) {
                unsigned long b =
                    tag(negative ? sign + 8 + 5 * mis : sign - 8 - 5 * mis, pmlen, 0x35);
                unsigned long ea = negative ? b - 16 : b + 16;
                int ld = negative ? K_LD_NEG : K_LD_POS;
                int sd = negative ? K_SD_NEG : K_SD_POS;
                access(how, ld, b, 0);
                expect_trap("E sign-cross",
                            how,
                            ld,
                            b,
                            virt ? CAUSE_LOAD_PAGE : CAUSE_LOAD_ACCESS,
                            xform(ea, pmlen, virt));
                access(how, sd, b, 0);
                expect_trap("E sign-cross",
                            how,
                            sd,
                            b,
                            virt ? CAUSE_STORE_PAGE : CAUSE_STORE_ACCESS,
                            xform(ea, pmlen, virt));
            }
        }
        /* Carry through every retained bit reaches low BRAM, including
         * address zero. Restore the instruction bytes by writing their
         * original value through each store form. */
        for (unsigned long result = 0; result <= 8; result += 8) {
            unsigned long original;
            __asm__ volatile("ld %0, 0(%1)" : "=r"(original) : "r"(result) : "memory");
            unsigned long b = tag((result - 16) & keep, pmlen, 0x23);
            const int loads[] = {K_LD_POS, K_CLD, K_FLD};
            const int stores[] = {K_SD_POS, K_CSD, K_FSD};
            for (int k = 0; k < 3; k++) {
                expect_value("E wrap-low", how, loads[k], b, access(how, loads[k], b, 0), original);
                access(how, stores[k], b, original);
                expect_trap("E wrap-low", how, stores[k], b, NO_TRAP, 0);
            }
        }
        unsigned long b = tag((3ul - 16) & keep, pmlen, 0x23);
        access(how, K_LD_POS, b, 0);
        expect_trap("E wrap-low-misaligned", how, K_LD_POS, b, CAUSE_LOAD_MISALIGN, 3);
        access(how, K_SD_POS, b, 0);
        expect_trap("E wrap-low-misaligned", how, K_SD_POS, b, CAUSE_STORE_MISALIGN, 3);
        b = tag(8, pmlen, 0x23);
        access(how, K_LD_NEG, b, 0);
        expect_trap("E wrap-high",
                    how,
                    K_LD_NEG,
                    b,
                    virt ? CAUSE_LOAD_PAGE : CAUSE_LOAD_ACCESS,
                    xform(b - 16, pmlen, virt));
        access(how, K_SD_NEG, b, 0);
        expect_trap("E wrap-high",
                    how,
                    K_SD_NEG,
                    b,
                    virt ? CAUSE_STORE_PAGE : CAUSE_STORE_ACCESS,
                    xform(b - 16, pmlen, virt));
    }
}

static void split_accesses(int pmlen, int virt)
{
    volatile uint8_t *mem = (volatile uint8_t *) (FRAME(0) + 0xff8);
    unsigned long expected = 0;
    for (int i = 0; i < 16; i++)
        mem[i] = (uint8_t) (0x20 + i);
    for (int i = 0; i < 8; i++)
        expected |= (unsigned long) mem[i + 3] << (8 * i);
    unsigned long b = tag((virt ? VA_LO : FRAME(0)) + 0xffb, pmlen, 0x51);
    for (int how = H_U; how <= H_MPRV_U; how++) {
        expect_value("F split-page", how, K_LD, b, access(how, K_LD, b, 0), expected);
        access(how, K_SD, b, expected);
        expect_trap("F split-page", how, K_SD, b, NO_TRAP, 0);
        if (virt) {
            unsigned long fault = tag(VA_LO + 0x6ffb, pmlen, 0x51);
            access(how, K_LD, fault, 0);
            expect_trap("F upper-page-fault", how, K_LD, fault, CAUSE_LOAD_PAGE, VA_LO + 0x7000);
            access(how, K_SD, fault, 0);
            expect_trap("F upper-page-fault", how, K_SD, fault, CAUSE_STORE_PAGE, VA_LO + 0x7000);
        }
        unsigned long a = tag(virt ? VA_LO : FRAME(0), pmlen, 0x12);
        unsigned long other = tag((virt ? VA_LO : FRAME(0)) + 64, pmlen, 0x34);
        volatile uint64_t *words = (volatile uint64_t *) FRAME(0);
        words[8] = 0x12345678;
        expect_value("F distinct-kept-forward",
                     how,
                     K_LD,
                     other,
                     store_load(how, a, other, 0x55, 1),
                     0x12345678);
        unsigned long loaded;
        unsigned long sc = lr_sc(how, a, other, 0x66, &loaded);
        expect_value("F distinct-kept-reservation", how, K_SC, other, sc, 1);
        for (int kind = K_CLEAN; kind <= K_INVAL; kind++) {
            access(how, kind, a, 0);
            expect_trap("F tagged-cmo", how, kind, a, NO_TRAP, 0);
        }
    }
}

static volatile unsigned long g_irq;

/* Preserve interrupted operands; synchronous exceptions use the access
 * helper's recovery point. MPRV windows use MPP=U, as MRET restores it. */
__attribute__((naked, aligned(4))) static void mode_timer_handler(void)
{
    __asm__ volatile("addi sp, sp, -32\n"
                     "sd t0, 0(sp)\n sd t1, 8(sp)\n sd t2, 16(sp)\n"
                     "csrr t0, mcause\n bgez t0, 2f\n"
                     "la t0, g_irq\n ld t1, 0(t0)\n addi t1, t1, 1\n sd t1, 0(t0)\n"
                     "andi t2, t1, 127\n addi t2, t2, 700\n"
                     "li t0, 0x40000010\n lw t1, 0(t0)\n add t1, t1, t2\n"
                     "li t0, 0x40000018\n sw t1, 0(t0)\n"
                     "ld t0, 0(sp)\n ld t1, 8(sp)\n ld t2, 16(sp)\n"
                     "addi sp, sp, 32\n mret\n"
                     "2: ld t0, 0(sp)\n ld t1, 8(sp)\n ld t2, 16(sp)\n"
                     "addi sp, sp, 32\n j pm_trap_handler\n");
}

static void mode_toggles(void)
{
    __asm__ volatile("csrw satp, zero\n sfence.vma" ::: "memory");
    set_trap_handler(&mode_timer_handler);
    g_irq = 0;
    MTIMECMP_HI = 0;
    MTIMECMP_LO = (uint32_t) rdmtime() + 100;
    enable_timer_interrupt();
    enable_interrupts();
    unsigned long raw = FRAME(0) + 0x800;
    unsigned long t7 = tag(raw, 7, 0x15);
    unsigned long t16 = tag(raw, 16, 0x1234);
    for (unsigned long i = 1; i <= 48; i++) {
        unsigned long got7 = 0, got16 = 0, got0 = 0, got_delayed = 0;
        g_cause = NO_TRAP;
        g_tval = NO_TRAP;
        __asm__ volatile(
            "la t0, 1f\n csrw mscratch, t0\n"
            "li t0, 0x1800\n csrc mstatus, t0\n"
            "csrs mstatus, %[mprv]\n"
            "csrw 0x10a, zero\n"
            /* Pair the divide and store after the PMM write.
             * The store's base is ready while its data waits. */
            ".option push\n .option norvc\n .balign 8\n nop\n"
            "csrw 0x10a, %[p7]\n"
            "divu t3, %[dividend], %[divisor]\n"
            "sd t3, 24(%[t7])\n ld %[rd], 24(%[t7])\n .option pop\n"
            "sd %[val], 0(%[t7])\n ld %[r7], 0(%[t7])\n"
            "csrw 0x10a, %[p16]\n"
            "sd %[val], 8(%[t16])\n ld %[r16], 8(%[t16])\n"
            "csrw 0x10a, zero\n"
            "sd %[val], 16(%[raw])\n ld %[r0], 16(%[raw])\n"
            "csrw 0x10a, %[p7]\n"
            "csrs mstatus, %[sum]\n"
            "sd %[val], 0(%[t7])\n ld %[r7], 0(%[t7])\n"
            "csrc mstatus, %[sum]\n"
            "csrs mstatus, %[mxr]\n"
            "sd %[val], 16(%[raw])\n ld %[r0], 16(%[raw])\n"
            "csrc mstatus, %[mxr]\n"
            "sd %[val], 0(%[t7])\n ld %[r7], 0(%[t7])\n"
            "1: csrc mstatus, %[mprv]\n"
            : [r7] "+&r"(got7), [r16] "+&r"(got16), [r0] "+&r"(got0), [rd] "+&r"(got_delayed)
            : [raw] "r"(raw),
              [t7] "r"(t7),
              [t16] "r"(t16),
              [val] "r"(i),
              [dividend] "r"((i + 0x11223344ul) * 7),
              [divisor] "r"(7ul),
              [p7] "r"(PMM_7 << PMM_SHIFT),
              [p16] "r"(PMM_16 << PMM_SHIFT),
              [mprv] "r"(MSTATUS_MPRV),
              [mxr] "r"(MSTATUS_MXR),
              [sum] "r"(1ul << 18)
            : "t0", "t1", "t2", "t3", "memory");
        expect_value("G mode-7", H_MPRV_U, K_LD, t7, got7, i);
        expect_value("G delayed-store", H_MPRV_U, K_LD, t7 + 24, got_delayed, i + 0x11223344ul);
        expect_value("G mode-16", H_MPRV_U, K_LD, t16, got16, i);
        expect_value("G mode-off", H_MPRV_U, K_LD, raw, got0, i);
    }
    disable_interrupts();
    disable_timer_interrupt();
    MTIMECMP_HI = ~0u;
    report(g_irq > 0, "G interrupts", -1, -1, g_irq);
    set_trap_handler(&pm_trap_handler);
}

static void sret_accesses(void)
{
    for (int pmlen = 7; pmlen <= 16; pmlen += 9) {
        unsigned long va = tag(FRAME(0) + 0x900, pmlen, 0x35);
        unsigned long out = 0;
        set_pmm(pmlen == 7 ? PMM_7 : PMM_16);
        g_cause = NO_TRAP;
        g_tval = NO_TRAP;
        __asm__ volatile("la t0, 1f\n csrw mscratch, t0\n"
                         "li t0, 0xa1900\n csrc mstatus, t0\n"
                         "li t0, 0x800\n csrs mstatus, t0\n"
                         "la t0, 3f\n csrw sepc, t0\n"
                         "la t0, 2f\n csrw mepc, t0\n mret\n"
                         "2: sret\n"
                         "3: sd %[value], 0(%[va])\n ld %[out], 0(%[va])\n ecall\n"
                         "1:\n"
                         : [out] "+&r"(out)
                         : [va] "r"(va), [value] "r"(0x9876ul)
                         : "t0", "t1", "t2", "t3", "memory");
        if (g_cause == CAUSE_ECALL_U)
            g_cause = NO_TRAP;
        expect_value("G sret-U", H_U, K_LD, va, out, 0x9876ul);
    }
}

/* NC/IO aliases are selected after the tagged VA reaches translation. */
static void pbmt_accesses(int pmlen)
{
    volatile uint64_t *word = (volatile uint64_t *) (FRAME(0) + 64);
    const int faults[] = {K_LR, K_SC, K_AMO, K_CBOZ};
    const int cmos[] = {K_CLEAN, K_FLUSH, K_INVAL};
    for (int page = PG_NC; page <= PG_IO; page++) {
        for (int how = H_U; how <= H_MPRV_U; how++) {
            unsigned long base = VA_LO + ((unsigned long) page << 12) + 64;
            unsigned long va = tag(base, pmlen, 0x5Aul);
            unsigned long other = tag(base, pmlen, 0x2Cul);
            unsigned long seed = 0x123456789ABCDEF0ul ^ (unsigned long) page;
            *word = seed;
            __asm__ volatile("fence rw, rw" ::: "memory");
            expect_value("H pbmt-load", how, K_LD, va, access(how, K_LD, va, 0), seed);
            access(how, K_SD, other, ~seed);
            expect_trap("H pbmt-store", how, K_SD, other, NO_TRAP, 0);
            __asm__ volatile("fence rw, rw" ::: "memory");
            expect_value("H pbmt-backing", how, K_SD, other, *word, ~seed);
            expect_value("H pbmt-cross-tag",
                         how,
                         K_LD,
                         other,
                         store_load(how, va, other, seed + 1, 1),
                         seed + 1);
            for (unsigned i = 0; i < sizeof(faults) / sizeof(faults[0]); i++) {
                access(how, faults[i], va, 1);
                expect_trap("H pbmt-atomic-fault",
                            how,
                            faults[i],
                            va,
                            faults[i] == K_LR ? CAUSE_LOAD_ACCESS : CAUSE_STORE_ACCESS,
                            base);
            }
            for (unsigned i = 0; i < sizeof(cmos) / sizeof(cmos[0]); i++) {
                access(how, cmos[i], va, 0);
                expect_trap("H pbmt-cmo", how, cmos[i], va, NO_TRAP, 0);
            }
        }
    }
}

static volatile unsigned long g_irq_bad_priv;

/* The timer is enabled only after MIE is cleared. It can first be taken
 * after entering U. Record MPP before returning to the tagged store loop. */
__attribute__((naked, aligned(4))) static void user_timer_handler(void)
{
    __asm__ volatile("addi sp, sp, -32\n"
                     "sd t0, 0(sp)\n sd t1, 8(sp)\n sd t2, 16(sp)\n"
                     "csrr t0, mcause\n bgez t0, 2f\n"
                     "csrr t0, mstatus\n li t1, 0x1800\n and t0, t0, t1\n"
                     "la t1, g_irq_bad_priv\n sd t0, 0(t1)\n"
                     "la t0, g_irq\n li t1, 1\n sd t1, 0(t0)\n"
                     "li t0, 0x4000001c\n li t1, -1\n sw t1, 0(t0)\n"
                     "ld t0, 0(sp)\n ld t1, 8(sp)\n ld t2, 16(sp)\n"
                     "addi sp, sp, 32\n mret\n"
                     "2: ld t0, 0(sp)\n ld t1, 8(sp)\n ld t2, 16(sp)\n"
                     "addi sp, sp, 32\n j pm_trap_handler\n");
}

static void user_interrupt(int pmlen)
{
    unsigned long raw = FRAME(2) + 0xc00;
    unsigned long va = tag(raw, pmlen, 0x35);
    unsigned long out = 0;
    g_irq = 0;
    g_irq_bad_priv = NO_TRAP;
    g_cause = g_tval = NO_TRAP;
    disable_interrupts();
    set_trap_handler(&user_timer_handler);
    MTIMECMP_HI = 0;
    MTIMECMP_LO = (uint32_t) rdmtime() + 700;
    enable_timer_interrupt();
    __asm__ volatile("la t0, 1f\n csrw mscratch, t0\n"
                     "li t0, 0x21800\n csrc mstatus, t0\n"
                     "la t0, 2f\n csrw mepc, t0\n mret\n"
                     "2: li t2, 4096\n"
                     "3: sd %[value], 0(%[va])\n sd %[value], 8(%[va])\n"
                     "sd %[value], 16(%[va])\n sd %[value], 24(%[va])\n"
                     "la t0, g_irq\n ld t1, 0(t0)\n bnez t1, 4f\n"
                     "addi t2, t2, -1\n bnez t2, 3b\n"
                     "4: sd %[value], 32(%[va])\n ld %[out], 32(%[va])\n ecall\n"
                     "1:\n"
                     : [out] "+&r"(out)
                     : [va] "r"(va), [value] "r"(0x7531ul)
                     : "t0", "t1", "t2", "t3", "memory");
    disable_timer_interrupt();
    MTIMECMP_HI = ~0u;
    set_trap_handler(&pm_trap_handler);
    report(g_irq == 1 && g_irq_bad_priv == 0, "K interrupt-from-U", H_U, K_SD, va);
    if (g_cause == CAUSE_ECALL_U)
        g_cause = NO_TRAP;
    expect_value("K interrupt-return", H_U, K_LD, va + 32, out, 0x7531);
    report(*(volatile uint64_t *) raw == 0x7531, "K interrupt-store-backing", H_U, K_SD, va);
}

/* Delegated data faults must retain the transformed address in stval.
 * Bare lets the S handler use the same code and data as M and U. Its ECALL
 * is not delegated and returns through the access helper's M recovery. */
static volatile unsigned long g_scause;
static volatile unsigned long g_stval;
static volatile unsigned long g_sstatus;

__attribute__((naked, aligned(4))) static void pm_s_trap_handler(void)
{
    __asm__ volatile("csrr t0, scause\n la t1, g_scause\n sd t0, 0(t1)\n"
                     "csrr t0, stval\n la t1, g_stval\n sd t0, 0(t1)\n"
                     "csrr t0, sstatus\n la t1, g_sstatus\n sd t0, 0(t1)\n"
                     "ecall\n");
}

static void supervisor_accesses(int pmlen)
{
    const unsigned long raw = FRAME(3) + 0x100;
    const unsigned long va = tag(raw, pmlen, 0x35);
    volatile uint64_t *word = (volatile uint64_t *) raw;
    *word = 0x2468;
    expect_value("I real-S-raw", H_S, K_LD, raw, access(H_S, K_LD, raw, 0), 0x2468);
    access(H_S, K_LD, va, 0);
    expect_trap("I real-S-tag", H_S, K_LD, va, CAUSE_LOAD_ACCESS, va);
    access(H_S, K_SD, va, 0x8765);
    expect_trap("I real-S-tag", H_S, K_SD, va, CAUSE_STORE_ACCESS, va);
    report(*word == 0x2468, "I real-S-backing", H_S, K_SD, va);

    unsigned long old_stvec = csr_read(stvec);
    csr_write(stvec, (unsigned long) &pm_s_trap_handler);
    csr_write(medeleg, (1ul << CAUSE_LOAD_ACCESS) | (1ul << CAUSE_STORE_ACCESS));
    for (int kind = K_LD; kind <= K_SD; kind++) {
        unsigned long bad = tag(0x30000008ul, pmlen, 0x35);
        unsigned long cause = kind == K_LD ? CAUSE_LOAD_ACCESS : CAUSE_STORE_ACCESS;
        g_scause = g_stval = g_sstatus = NO_TRAP;
        access(H_U, kind, bad, 0x8765);
        report(g_cause == CAUSE_ECALL_S && g_scause == cause && g_stval == 0x30000008ul &&
                   !(g_sstatus & (1ul << 8)),
               "I delegated-stval",
               H_U,
               kind,
               bad);
        if (g_scause != cause || g_stval != 0x30000008ul)
            uart_printf(
                "  scause=0x%lx stval=0x%016lx want 0x%016lx\r\n", g_scause, g_stval, 0x30000008ul);
    }
    csr_write(medeleg, 0);
    csr_write(stvec, old_stvec);
}

/* Both leaves are valid. A read-only U page rejects the store and a
 * supervisor page rejects the U load, after the tagged VA is transformed. */
static void permission_faults(int pmlen)
{
    unsigned long ro = VA_LO + ((unsigned long) PG_RO << 12) + 0x100;
    unsigned long supervisor = VA_LO + ((unsigned long) PG_S_ONLY << 12) + 0x100;
    unsigned long ro_tag = tag(ro, pmlen, 0x35);
    unsigned long s_tag = tag(supervisor, pmlen, 0x35);
    volatile uint64_t *word = (volatile uint64_t *) (FRAME(3) + 0x100);
    *word = 0x2468;
    for (int how = H_U; how <= H_MPRV_U; how++) {
        expect_value("J read-only-load", how, K_LD, ro_tag, access(how, K_LD, ro_tag, 0), 0x2468);
        access(how, K_SD, ro_tag, 0x8765);
        expect_trap("J permission-store", how, K_SD, ro_tag, CAUSE_STORE_PAGE, ro);
        report(*word == 0x2468, "J read-only-backing", how, K_SD, ro_tag);
        access(how, K_LD, s_tag, 0);
        expect_trap("J permission-load", how, K_LD, s_tag, CAUSE_LOAD_PAGE, supervisor);
    }
}

/*
 * Section L. The program builds for a scalar -march, so each vector asm block
 * enables the V extension for itself and restores the build's setting. The
 * blocks run only after vector_init() has found misa.V set.
 */
#ifndef VEC_VLEN
#define VEC_VLEN 0
#endif
#define MISA_V (1ul << 21)
#define MSTATUS_VS (3ul << 9)
#define MSTATUS_VS_INITIAL (1ul << 9)
#define V_WORDS 8
#define V_SENTINEL 0xDEADBEEFCAFEF00Dul

static unsigned long g_vlenb;
static unsigned long g_vstart;
static unsigned long g_vl;
/* The vector register dump, the store source and the index vector. They sit in
 * memory M mode and the vector unit both reach without translation. */
static volatile uint64_t g_vres[V_WORDS] __attribute__((aligned(64)));
static volatile uint64_t g_vsrc[V_WORDS] __attribute__((aligned(64)));
static volatile uint32_t g_vidx[V_WORDS] __attribute__((aligned(64)));

/*
 * One privilege window around a vector memory instruction, like access(). The
 * element width and length are set in M mode first, and the setup text loads
 * the store source or index vector there. After the window, back in M mode,
 * the vstart and vl CSRs are recorded and cleared, and the dump text stores
 * v8 through res. vstart is nonzero after a fault in the middle of the access.
 */
#define V_WINDOW(vtype, setup, insn, dump)                                                         \
    __asm__ volatile(".option push\n"                                                              \
                     ".option arch, +v\n"                                                          \
                     "csrw 0x008, zero\n"                                                          \
                     "vsetvli zero, %[avl], " vtype "\n" setup "la   t0, 1f\n"                     \
                     "csrw mscratch, t0\n"                                                         \
                     "li   t0, 0x1800\n"                                                           \
                     "csrc mstatus, t0\n"                                                          \
                     "csrs mstatus, %[mprv]\n"                                                     \
                     "beqz %[to_lower], 3f\n"                                                      \
                     "la   t0, 3f\n"                                                               \
                     "csrw mepc, t0\n"                                                             \
                     "mret\n"                                                                      \
                     "3: " insn "\n"                                                               \
                     "bnez %[to_lower], 6f\n"                                                      \
                     "1:\n"                                                                        \
                     "csrc mstatus, %[mprv]\n"                                                     \
                     "j    7f\n"                                                                   \
                     "6: ecall\n"                                                                  \
                     "7: csrr %[vstart], 0x008\n"                                                  \
                     "csrr %[vl], 0xC20\n"                                                         \
                     "csrw 0x008, zero\n" dump ".option pop\n"                                     \
                     : [vstart] "=&r"(vstart), [vl] "=&r"(vl)                                      \
                     : [va] "r"(va),                                                               \
                       [arg] "r"(arg),                                                             \
                       [res] "r"(res),                                                             \
                       [avl] "r"(avl),                                                             \
                       [mprv] "r"(mprv),                                                           \
                       [to_lower] "r"(to_lower)                                                    \
                     : "t0", "t1", "t2", "t3", "memory")

/*
 * One vector memory access at va with avl elements. arg is the stride of
 * vlse64.v, the index table of vluxei32.v or the source of vse64.v. A load
 * leaves its register in res.
 */
static void vaccess(
    int how, int kind, unsigned long va, unsigned long arg, unsigned long avl, volatile void *res)
{
    unsigned long mprv = (how == H_MPRV_U) ? MSTATUS_MPRV : 0ul;
    unsigned long to_lower = (how == H_U);
    unsigned long vstart = 0, vl = 0;
    g_cause = NO_TRAP;
    g_tval = NO_TRAP;
    switch (kind) {
        case K_VLE64:
            V_WINDOW("e64, m1, tu, mu", "", "vle64.v v8, (%[va])", "vse64.v v8, (%[res])\n");
            break;
        case K_VSE64:
            V_WINDOW("e64, m1, tu, mu", "vle64.v v8, (%[arg])\n", "vse64.v v8, (%[va])", "");
            break;
        case K_VLSE64:
            V_WINDOW(
                "e64, m1, tu, mu", "", "vlse64.v v8, (%[va]), %[arg]", "vse64.v v8, (%[res])\n");
            break;
        case K_VLUXEI32:
            V_WINDOW("e64, m1, tu, mu",
                     "vle32.v v16, (%[arg])\n",
                     "vluxei32.v v8, (%[va]), v16",
                     "vse64.v v8, (%[res])\n");
            break;
        default:
            V_WINDOW("e32, m1, tu, mu", "", "vle32ff.v v8, (%[va])", "vse32.v v8, (%[res])\n");
            break;
    }
    if (how == H_U && g_cause == CAUSE_ECALL_U) {
        g_cause = NO_TRAP;
        g_tval = NO_TRAP;
    }
    g_vstart = vstart;
    g_vl = vl;
}

static unsigned long vpat(unsigned long salt, unsigned i)
{
    return 0x9E3779B97F4A7C15ul * (salt * 16 + i + 1);
}

/* Physical address of doubleword element i of an access whose first element is at pa. */
static unsigned long velem(int kind, unsigned long pa, unsigned long stride, unsigned i)
{
    if (kind == K_VLSE64)
        return pa + stride * i;
    if (kind == K_VLUXEI32)
        return pa + g_vidx[i];
    return pa + 8ul * i;
}

/* A recorded value that does not depend on the access having completed. */
static void expect_data(
    const char *name, int how, int kind, unsigned long va, unsigned long got, unsigned long want)
{
    int ok = got == want;
    report(ok, name, how, kind, va);
    if (!ok)
        uart_printf("  got 0x%016lx want 0x%016lx\r\n", got, want);
}

/* A load that must complete. M mode first writes each element's doubleword
 * through its physical address, unless init is clear. */
static void vload_ok(const char *name,
                     int how,
                     int kind,
                     unsigned long va,
                     unsigned long pa,
                     unsigned long stride,
                     unsigned n,
                     unsigned long salt,
                     int init)
{
    if (init) {
        for (unsigned i = 0; i < n; i++)
            *(volatile uint64_t *) velem(kind, pa, stride, i) = vpat(salt, i);
    }
    for (unsigned i = 0; i < V_WORDS; i++)
        g_vres[i] = V_SENTINEL;
    __asm__ volatile("fence rw, rw" ::: "memory");
    vaccess(how, kind, va, kind == K_VLUXEI32 ? (unsigned long) g_vidx : stride, n, g_vres);
    for (unsigned i = 0; i < n; i++)
        expect_value(name, how, kind, va, g_vres[i], vpat(salt, i));
}

/* A vse64.v that must complete; M mode reads the stored doublewords back. */
static void vstore_ok(
    const char *name, int how, unsigned long va, unsigned long pa, unsigned n, unsigned long salt)
{
    for (unsigned i = 0; i < n; i++) {
        g_vsrc[i] = vpat(salt, i);
        *(volatile uint64_t *) (pa + 8ul * i) = V_SENTINEL;
    }
    __asm__ volatile("fence rw, rw" ::: "memory");
    vaccess(how, K_VSE64, va, (unsigned long) g_vsrc, n, g_vres);
    __asm__ volatile("fence rw, rw" ::: "memory");
    for (unsigned i = 0; i < n; i++)
        expect_value(name, how, K_VSE64, va, *(volatile uint64_t *) (pa + 8ul * i), vpat(salt, i));
}

/* An access that traps at element elem with cause and xtval = tval. */
static void vfault(const char *name,
                   int how,
                   int kind,
                   unsigned long va,
                   unsigned long arg,
                   unsigned n,
                   unsigned long cause,
                   unsigned long tval,
                   unsigned long elem)
{
    vaccess(how, kind, va, arg, kind == K_VLE32FF ? 2ul * n : n, g_vres);
    expect_trap(name, how, kind, va, cause, tval);
    expect_data(name, how, kind, va, g_vstart, elem);
}

/* A vse64.v whose second half faults. The first half is stored, and with
 * tail set the doublewords behind the fault are written to detect stores. */
static void vstore_fault(const char *name,
                         int how,
                         unsigned long va,
                         unsigned long pa,
                         unsigned n,
                         int tail,
                         unsigned long cause,
                         unsigned long tval)
{
    unsigned keep = n / 2;
    for (unsigned i = 0; i < n; i++) {
        g_vsrc[i] = vpat(5, i);
        if (i < keep || tail)
            *(volatile uint64_t *) (pa + 8ul * i) = V_SENTINEL;
    }
    __asm__ volatile("fence rw, rw" ::: "memory");
    vfault(name, how, K_VSE64, va, (unsigned long) g_vsrc, n, cause, tval, keep);
    __asm__ volatile("fence rw, rw" ::: "memory");
    for (unsigned i = 0; i < n; i++) {
        if (i < keep || tail)
            expect_data(name,
                        how,
                        K_VSE64,
                        va,
                        *(volatile uint64_t *) (pa + 8ul * i),
                        i < keep ? vpat(5, i) : V_SENTINEL);
    }
}

/* vle32ff.v with n32 elements, of which the first vl are on pages that
 * translate: the instruction completes with vl trimmed to that count. */
static void
vff(const char *name, int how, unsigned long va, unsigned long pa, unsigned n32, unsigned vl)
{
    for (unsigned i = 0; i < (vl + 1) / 2; i++)
        *(volatile uint64_t *) (pa + 8ul * i) = vpat(6, i);
    for (unsigned i = 0; i < V_WORDS; i++)
        g_vres[i] = V_SENTINEL;
    __asm__ volatile("fence rw, rw" ::: "memory");
    vaccess(how, K_VLE32FF, va, 0, n32, g_vres);
    expect_trap(name, how, K_VLE32FF, va, NO_TRAP, 0);
    expect_data(name, how, K_VLE32FF, va, g_vl, vl);
    for (unsigned i = 0; i < vl; i++)
        expect_data(name,
                    how,
                    K_VLE32FF,
                    va,
                    (uint32_t) (g_vres[i / 2] >> (32 * (i & 1))),
                    (uint32_t) (vpat(6, i / 2) >> (32 * (i & 1))));
}

static void vector_init(void)
{
    if (!(csr_read(misa) & MISA_V)) {
        if (VEC_VLEN != 0)
            report(0, "L misa.V advertised", -1, -1, 0);
        uart_puts("L vector accesses skipped: misa.V clear\r\n");
        return;
    }
    csr_set(mstatus, MSTATUS_VS_INITIAL);
    __asm__ volatile(".option push\n.option arch, +v\ncsrr %0, 0xC22\n.option pop" : "=r"(g_vlenb));
    csr_clear(mstatus, MSTATUS_VS);
    int ok = g_vlenb >= 16 && g_vlenb <= 64 && (g_vlenb & (g_vlenb - 1)) == 0 &&
             (VEC_VLEN == 0 || g_vlenb == VEC_VLEN / 8ul);
    report(ok, "L vlenb", -1, -1, g_vlenb);
    if (!ok)
        g_vlenb = 0;
    uart_printf("L vector accesses enabled: vlenb=%lu\r\n", g_vlenb);
}

/* The end of the DDR a program can use: Bare vector accesses fault from here on.
 * An RVY design keeps its capability tags in the top 1/128 of DDR and gives an
 * access fault there, so its last page of memory lies below them. */
#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#define FROST_DDR_CAPACITY_LOG2_BYTES 30
#endif
#ifdef FROST_RVY_TAG_TABLE
#define PM_DDR_END                                                                                 \
    (0x80000000ul + (1ul << FROST_DDR_CAPACITY_LOG2_BYTES) -                                       \
     (1ul << (FROST_DDR_CAPACITY_LOG2_BYTES - 7)))
#else
#define PM_DDR_END (0x80000000ul + (1ul << FROST_DDR_CAPACITY_LOG2_BYTES))
#endif

/* Delegated vector faults: stval is the transformed address, like mtval. Bare
 * only, so the S handler and its data need no translation. */
static void vector_delegated(int pmlen, unsigned n)
{
    const unsigned long t = pmlen == 7 ? 0x3Dul : 0x2BCDul;
    const unsigned half = n / 2;
    const unsigned long end = PM_DDR_END;
    unsigned long old_stvec = csr_read(stvec);
    csr_write(stvec, (unsigned long) &pm_s_trap_handler);
    csr_write(medeleg, (1ul << CAUSE_LOAD_ACCESS) | (1ul << CAUSE_STORE_ACCESS));
    for (int kind = K_VLE64; kind <= K_VLE32FF; kind++) {
        if (kind == K_VLUXEI32)
            continue;
        unsigned long va = tag(end - 8ul * half, pmlen, t);
        unsigned long arg = 0;
        unsigned long at = end;
        unsigned elem = half;
        if (kind == K_VSE64)
            arg = (unsigned long) g_vsrc;
        if (kind == K_VLSE64) {
            va = tag(end - 0x1000ul, pmlen, t);
            arg = 0x1000ul;
            elem = 1;
        }
        if (kind == K_VLE32FF) {
            va = tag(end + 0x10ul, pmlen, t);
            at = end + 0x10ul;
            elem = 0;
        }
        unsigned long cause = kind == K_VSE64 ? CAUSE_STORE_ACCESS : CAUSE_LOAD_ACCESS;
        unsigned long want = xform(tag(at, pmlen, t), pmlen, 0);
        g_scause = g_stval = g_sstatus = NO_TRAP;
        vaccess(H_U, kind, va, arg, kind == K_VLE32FF ? 2ul * n : n, g_vres);
        report(g_cause == CAUSE_ECALL_S && g_scause == cause && g_stval == want &&
                   g_vstart == elem && !(g_sstatus & (1ul << 8)),
               "L delegated-stval",
               H_U,
               kind,
               va);
        if (g_scause != cause || g_stval != want || g_vstart != elem)
            uart_printf("  scause=0x%lx stval=0x%016lx want 0x%lx 0x%016lx vstart=0x%lx\r\n",
                        g_scause,
                        g_stval,
                        cause,
                        want,
                        g_vstart);
    }
    csr_write(medeleg, 0);
    csr_write(stvec, old_stvec);
}

/* Section L for one PMLEN and translation mode. Pages 0 and 1 are frames 0
 * and 1, which are contiguous. A readable page 6 is followed by an unmapped
 * page 7, page 10 (read-only) by supervisor-only page 11, and writable
 * page 12 by read-only page 13. Bare has no pages: DDR ends at PM_DDR_END. */
static void vector_pm(int pmlen, int virt)
{
    if (g_vlenb == 0)
        return;
    const unsigned n = (unsigned) (g_vlenb / 8);
    const unsigned half = n / 2;
    const unsigned long t1 = pmlen == 7 ? 0x5Aul : 0xBEEFul;
    const unsigned long t2 = pmlen == 7 ? 0x25ul : 0x1234ul;
    const unsigned long cause_ld = virt ? CAUSE_LOAD_PAGE : CAUSE_LOAD_ACCESS;
    const unsigned long cause_st = virt ? CAUSE_STORE_PAGE : CAUSE_STORE_ACCESS;
    const unsigned long stride = (0x1E00ul / (n - 1)) & ~7ul;
    const unsigned long cross = 0x1000ul - 8ul * half;
    const int before = g_passes + g_fails;
    csr_set(mstatus, MSTATUS_VS_INITIAL);
    for (int how = H_U; how <= H_MPRV_U; how++) {
        for (int up = 0; up <= (virt ? 1 : 0); up++) {
            const unsigned long v0 = virt ? (up ? VA_UP : VA_LO) : FRAME(0);
            const unsigned long ld_end = virt ? v0 + 0x7000ul : PM_DDR_END;
            const unsigned long ld_end_pa = virt ? FRAME(2) + 0x1000ul : PM_DDR_END;
            const unsigned long st_end = virt ? v0 + 0xD000ul : PM_DDR_END;
            const unsigned long st_end_pa = virt ? FRAME(5) : PM_DDR_END;
            const unsigned long sup_end = v0 + 0xB000ul;

            /* Unit stride on one page and across two pages that both translate;
             * the store is read back through a second tag. */
            vload_ok("L unit-load",
                     how,
                     K_VLE64,
                     tag(v0 + 0x100, pmlen, t1),
                     FRAME(0) + 0x100,
                     0,
                     n,
                     1,
                     1);
            vload_ok("L straddle-load",
                     how,
                     K_VLE64,
                     tag(v0 + cross, pmlen, t1),
                     FRAME(0) + cross,
                     0,
                     n,
                     2,
                     1);
            vstore_ok("L unit-store", how, tag(v0 + 0x200, pmlen, t1), FRAME(0) + 0x200, n, 3);
            vload_ok("L tag-switch",
                     how,
                     K_VLE64,
                     tag(v0 + 0x200, pmlen, t2),
                     FRAME(0) + 0x200,
                     0,
                     n,
                     3,
                     0);
            vstore_ok("L straddle-store", how, tag(v0 + cross, pmlen, t1), FRAME(0) + cross, n, 4);
            vload_ok("L tag-switch",
                     how,
                     K_VLE64,
                     tag(v0 + cross, pmlen, t2),
                     FRAME(0) + cross,
                     0,
                     n,
                     4,
                     0);
            /* Per-element addresses: strided, and indexed with scrambled offsets. */
            vload_ok("L strided",
                     how,
                     K_VLSE64,
                     tag(v0 + 0x100, pmlen, t1),
                     FRAME(0) + 0x100,
                     stride,
                     n,
                     5,
                     1);
            for (unsigned i = 0; i < n; i++)
                g_vidx[i] = (uint32_t) ((((n - 1 - i) * 0x1F00ul / (n - 1)) & ~7ul) + 0x18ul);
            vload_ok("L indexed", how, K_VLUXEI32, tag(v0, pmlen, t1), FRAME(0), 0, n, 6, 1);
            vff("L ff-whole", how, tag(v0 + 0x300, pmlen, t1), FRAME(0) + 0x300, 2 * n, 2 * n);

            /* The second page faults: the first half completes, vstart names
             * the first element on that page, and xtval is the transformed
             * address of the page. */
            vfault("L straddle-load-fault",
                   how,
                   K_VLE64,
                   tag(ld_end - 8ul * half, pmlen, t1),
                   0,
                   n,
                   cause_ld,
                   xform(tag(ld_end, pmlen, t1), pmlen, virt),
                   half);
            vstore_fault("L straddle-store-fault",
                         how,
                         tag(st_end - 8ul * half, pmlen, t1),
                         st_end_pa - 8ul * half,
                         n,
                         virt,
                         cause_st,
                         xform(tag(st_end, pmlen, t1), pmlen, virt));
            if (virt)
                vfault("L straddle-supervisor-fault",
                       how,
                       K_VLE64,
                       tag(sup_end - 8ul * half, pmlen, t1),
                       0,
                       n,
                       cause_ld,
                       xform(tag(sup_end, pmlen, t1), pmlen, virt),
                       half);
            /* One element faults: xtval is that element's address. */
            vfault("L strided-fault",
                   how,
                   K_VLSE64,
                   tag(ld_end - 0x1000ul, pmlen, t1),
                   0x1000ul,
                   n,
                   cause_ld,
                   xform(tag(ld_end, pmlen, t1), pmlen, virt),
                   1);
            for (unsigned i = 0; i < n; i++)
                g_vidx[i] = i == half ? 0x1008u : 0x40u + 0x20u * i;
            vfault("L indexed-fault",
                   how,
                   K_VLUXEI32,
                   tag(ld_end - 0x1000ul, pmlen, t1),
                   (unsigned long) g_vidx,
                   n,
                   cause_ld,
                   xform(tag(ld_end + 8, pmlen, t1), pmlen, virt),
                   half);
            /* Fault-only-first: trimmed at the page, or a trap on element 0. */
            vff("L ff-trim", how, tag(ld_end - 4ul * n, pmlen, t1), ld_end_pa - 4ul * n, 2 * n, n);
            vfault("L ff-element0-fault",
                   how,
                   K_VLE32FF,
                   tag(ld_end + 0x10, pmlen, t1),
                   0,
                   n,
                   cause_ld,
                   xform(tag(ld_end + 0x10, pmlen, t1), pmlen, virt),
                   0);

            /* Pointers that are not canonical once masked fault before any
             * element transfers, with the transformed address in xtval. Both
             * halves flip the kept sign bit, and PMLEN 7 also bits 54:48. */
            for (int form = 0; form < 2; form++) {
                if (form == 1 && pmlen != 7)
                    continue;
                unsigned long bad =
                    tag(v0 + 0x100, pmlen, t1) ^ (form ? (0x5Aul << 48) : (1ul << (63 - pmlen)));
                unsigned long want = xform(bad, pmlen, virt);
                for (unsigned i = 0; i < n; i++)
                    g_vidx[i] = 0x40u + 0x20u * i;
                vfault("L noncanonical-load", how, K_VLE64, bad, 0, n, cause_ld, want, 0);
                vfault("L noncanonical-store",
                       how,
                       K_VSE64,
                       bad,
                       (unsigned long) g_vsrc,
                       n,
                       cause_st,
                       want,
                       0);
                vfault("L noncanonical-strided", how, K_VLSE64, bad, 8, n, cause_ld, want, 0);
                vfault("L noncanonical-indexed",
                       how,
                       K_VLUXEI32,
                       bad,
                       (unsigned long) g_vidx,
                       n,
                       cause_ld,
                       xform(bad + 0x40, pmlen, virt),
                       0);
                vfault("L noncanonical-ff", how, K_VLE32FF, bad, 0, n, cause_ld, want, 0);
            }
        }
    }
    if (!virt)
        vector_delegated(pmlen, n);
    csr_clear(mstatus, MSTATUS_VS);
    uart_printf("L %s PMLEN %d: %d vector checks\r\n",
                virt ? "Sv39" : "Bare",
                pmlen,
                g_passes + g_fails - before);
}

int main(void)
{
    /* Grant S access to the extension state exercised below. */
    csr_write(0x30c, 1ul << 62);
    volatile uint64_t bram_page[512] __attribute__((aligned(4096)));
    g_bram_page = bram_page;
    uart_puts("\r\n=== Ssnpm pointer masking test ===\r\n");
    set_trap_handler(&pm_trap_handler);
    csr_write(medeleg, 0);
    build_tables();
    for (int p = 0; p < 4; p++)
        for (int i = 0; i < 512; i++)
            ((volatile uint64_t *) FRAME(p))[i] = 0;
    csr_write(0x30A, ENVCFG_CBO | ENVCFG_PBMTE);

    /* A: WARL. */
    {
        g_cause = NO_TRAP;
        expect_value("A reset", -1, -1, 0, senvcfg_read() & PMM_MASK, 0);
        senvcfg_write(1ul << PMM_SHIFT);
        expect_value("A pmm-01-keeps-00", -1, -1, 0, senvcfg_read() & PMM_MASK, 0);
        senvcfg_write(PMM_7 << PMM_SHIFT);
        unsigned long r7 = senvcfg_read() & PMM_MASK;
        senvcfg_write(1ul << PMM_SHIFT); /* reserved 01: keeps 10 */
        unsigned long r1 = senvcfg_read() & PMM_MASK;
        senvcfg_write(PMM_16 << PMM_SHIFT);
        unsigned long r16 = senvcfg_read() & PMM_MASK;
        senvcfg_write(1ul << PMM_SHIFT); /* keeps 11 */
        unsigned long r1b = senvcfg_read() & PMM_MASK;
        senvcfg_write(0);
        unsigned long r0 = senvcfg_read() & PMM_MASK;
        g_cause = NO_TRAP;
        expect_value("A pmm-10", -1, -1, 0, r7, PMM_7 << PMM_SHIFT);
        expect_value("A pmm-01-keeps-10", -1, -1, 0, r1, PMM_7 << PMM_SHIFT);
        expect_value("A pmm-11", -1, -1, 0, r16, PMM_16 << PMM_SHIFT);
        expect_value("A pmm-01-keeps-11", -1, -1, 0, r1b, PMM_16 << PMM_SHIFT);
        expect_value("A pmm-00", -1, -1, 0, r0, 0);
    }

    vector_init();
    mode_toggles();
    sret_accesses();

    for (int virt = 1; virt >= 0; virt--) {
        if (virt)
            __asm__ volatile("csrw satp, %0\n sfence.vma" : : "r"(SATP_SV39 | (PT_ROOT >> 12)));
        else
            __asm__ volatile("csrw satp, zero\n sfence.vma");
        uart_puts(virt ? "--- Sv39 ---\r\n" : "--- Bare ---\r\n");

        /* D first, with PMM = 00: nothing is masked. */
        set_pmm(PMM_OFF);
        unmasked("D pmm-00", virt, virt ? VA_LO : FRAME(0), FRAME(0));

        for (int pmlen = 7; pmlen <= 16; pmlen += 9) {
            set_pmm(pmlen == 7 ? PMM_7 : PMM_16);
            boundary_accesses(pmlen, virt);
            split_accesses(pmlen, virt);
            if (virt) {
                permission_faults(pmlen);
                pbmt_accesses(pmlen);
                tagged_accesses(pmlen == 7 ? "B sv39-ddr-7" : "B sv39-ddr-16",
                                pmlen,
                                1,
                                VA_LO,
                                (volatile uint64_t *) FRAME(0));
                tagged_accesses(pmlen == 7 ? "B sv39-up-7" : "B sv39-up-16",
                                pmlen,
                                1,
                                VA_UP + 0x1000,
                                (volatile uint64_t *) FRAME(1));
                tagged_accesses(pmlen == 7 ? "B sv39-bram-7" : "B sv39-bram-16",
                                pmlen,
                                1,
                                VA_LO + ((unsigned long) PG_BRAM << 12),
                                g_bram_page);
                masked_faults(pmlen == 7 ? "C sv39-7" : "C sv39-16",
                              pmlen,
                              1,
                              VA_LO + 0x2000,
                              VA_LO + ((unsigned long) PG_BRAM << 12));
            } else {
                supervisor_accesses(pmlen);
                user_interrupt(pmlen);
                tagged_accesses(pmlen == 7 ? "B bare-ddr-7" : "B bare-ddr-16",
                                pmlen,
                                0,
                                FRAME(2),
                                (volatile uint64_t *) FRAME(2));
                tagged_accesses(pmlen == 7 ? "B bare-bram-7" : "B bare-bram-16",
                                pmlen,
                                0,
                                (unsigned long) g_bram_page,
                                g_bram_page);
                masked_faults(pmlen == 7 ? "C bare-7" : "C bare-16",
                              pmlen,
                              0,
                              FRAME(3),
                              (unsigned long) g_bram_page);
            }
            /* D: S, M, MXR and fetch stay unmasked. */
            unmasked(pmlen == 7 ? "D unmasked-7" : "D unmasked-16",
                     virt,
                     virt ? VA_LO : FRAME(0),
                     FRAME(0));
            {
                unsigned long pc = tag((unsigned long) &pm_trap_handler, pmlen, 0x3ul);
                fetch_u(pc);
                expect_trap(pmlen == 7 ? "D fetch-7" : "D fetch-16",
                            H_U,
                            -1,
                            pc,
                            virt ? CAUSE_FETCH_PAGE : CAUSE_FETCH_ACCESS,
                            pc);
            }
            vector_pm(pmlen, virt);
            uart_printf("%s PMLEN %d: %d checks passed, %d failed so far\r\n",
                        virt ? "Sv39" : "Bare",
                        pmlen,
                        g_passes,
                        g_fails);
        }
    }

    __asm__ volatile("csrw satp, zero\n sfence.vma");
    senvcfg_write(0);
    csr_write(0x30A, 0);
    uart_printf("\r\npasses=%d failures=%d\r\n", g_passes, g_fails);
    uart_puts(g_fails == 0 ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
