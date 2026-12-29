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
 * vsetvli, vsetivli and vsetvl: rd, vl, vtype and vstart after each, against
 * a reference model of the specification's rules (Spike's set_vl), at the
 * requested VLEN (runtime vlenb in standalone builds). Sweeps every vsew,
 * vlmul, vta and vma value plus reserved bits, and AVL around VLMAX; covers
 * the rs1 = x0 forms (VLMAX, and keep with rd = x0), a dependent use of rd,
 * back-to-back configuration, the Dirty setting of mstatus.VS, and the
 * illegal-instruction trap while VS is Off. Reserved configuration opcodes
 * trap, while reserved vtype immediate bits retire with vill. Instructions
 * are emitted as encodings so the program builds without V in -march.
 */

#include <stdint.h>

#include "csr.h"
#include "uart.h"

#define MSTATUS_VS (3ul << 9)
#define VS_OFF 0ul
#define VS_INITIAL (1ul << 9)
#define VS_CLEAN (2ul << 9)
#define VS_DIRTY (3ul << 9)
#define VILL (1ul << 63)

static int g_ok = 1;
static unsigned long g_vlen;
static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tval;
static volatile unsigned long g_traps;

__attribute__((naked, aligned(4))) static void vsetvl_trap_handler(void)
{
    __asm__ volatile("addi sp, sp, -32\n sd t0, 0(sp)\n sd t1, 8(sp)\n sd t2, 16(sp)\n"
                     "csrr t0, mcause\n"
                     "la   t1, g_cause\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la   t1, g_epc\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t1, mtval\n"
                     "la   t2, g_tval\n"
                     "sd   t1, 0(t2)\n"
                     "la   t2, g_traps\n"
                     "ld   t1, 0(t2)\n"
                     "addi t1, t1, 1\n"
                     "sd   t1, 0(t2)\n"
                     "addi t0, t0, 4\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n"
                     "csrs mstatus, t0\n"
                     "ld t0, 0(sp)\n ld t1, 8(sp)\n ld t2, 16(sp)\n addi sp, sp, 32\n mret\n");
}

static void check(const char *name, unsigned long got, unsigned long want)
{
    if (got != want) {
        g_ok = 0;
        uart_printf("[FAIL] %s got=%lx want=%lx\n", name, got, want);
    }
}

/* Reference: VLMAX for a vtype, 0 when it is illegal (vill). */
#if defined(FROST_VECTOR_ZVVM_STATE) && FROST_VECTOR_ZVVM_STATE
static unsigned long g_zvvm_fmt;

static unsigned long ref_zvvm_lambda(unsigned long vsew)
{
    if (vsew == 0)
        return 3ul;
    if (vsew == 1)
        return 2ul;
    if (vsew <= 3)
        return 1ul;
    return 0ul;
}
#endif

static unsigned long ref_vlmax(unsigned long vtype)
{
    unsigned long vsew = (vtype >> 3) & 7, vlmul = vtype & 7;
#if defined(FROST_VECTOR_ZVVM_STATE) && FROST_VECTOR_ZVVM_STATE
    if ((vtype & ~((0x3ful << 57) | 0xfful)) != 0)
        return 0;
#else
    if (vtype >> 8)
        return 0;
#endif
    if (vlmul == 4 || vsew > 3)
        return 0;
    unsigned long sew = 8ul << vsew;
    if (vlmul >= 5) {
        unsigned long div = 1ul << (8 - vlmul); /* 5 -> 8, 6 -> 4, 7 -> 2 */
        if (sew * div > 64)
            return 0;
        return g_vlen / sew / div;
    }
    return (g_vlen / sew) << vlmul;
}

static unsigned long ref_vtype(unsigned long vtype)
{
#if defined(FROST_VECTOR_ZVVM_STATE) && FROST_VECTOR_ZVVM_STATE
    if (!ref_vlmax(vtype))
        return VILL;
    unsigned long vsew = (vtype >> 3) & 7;
    return (ref_zvvm_lambda(vsew) << 60) | (g_zvvm_fmt << 57) | (vtype & 0xff);
#else
    return ref_vlmax(vtype) ? (vtype & 0xff) : VILL;
#endif
}

static unsigned long min_ul(unsigned long a, unsigned long b)
{
    return a < b ? a : b;
}

static unsigned long read_vl(void)
{
    unsigned long v;
    __asm__ volatile("csrr %0, 0xC20" : "=r"(v));
    return v;
}

static unsigned long read_vtype(void)
{
    unsigned long v;
    __asm__ volatile("csrr %0, 0xC21" : "=r"(v));
    return v;
}

static unsigned long read_vstart(void)
{
    unsigned long v;
    __asm__ volatile("csrr %0, 0x008" : "=r"(v));
    return v;
}

static void write_vstart(unsigned long v)
{
    __asm__ volatile("csrw 0x008, %0" ::"r"(v) : "memory");
}

/* vsetvl rd, rs1, rs2 */
static unsigned long do_vsetvl(unsigned long avl, unsigned long vtype)
{
    unsigned long rd;
    __asm__ volatile(".insn r 0x57, 7, 0x40, %0, %1, %2"
                     : "=r"(rd)
                     : "r"(avl), "r"(vtype)
                     : "memory");
#if defined(FROST_VECTOR_ZVVM_STATE) && FROST_VECTOR_ZVVM_STATE
    g_zvvm_fmt = ref_vlmax(vtype) ? ((vtype >> 57) & 7ul) : 0ul;
#endif
    return rd;
}

static void
check_state(const char *name, unsigned long rd, unsigned long want_vl, unsigned long vtype)
{
    int was_ok = g_ok;
    unsigned long vl = read_vl(), vt = read_vtype(), vs = read_vstart();
    check(name, rd, want_vl);
    check("  vl", vl, want_vl);
    check("  vtype", vt, ref_vtype(vtype));
    check("  vstart", vs, 0);
    if (was_ok && !g_ok)
        uart_printf("  first failure: vtype %lx\n", vtype);
}

#define VSET_T4(imm, src) (((imm) << 20) | ((src) << 15) | (7u << 12) | (29u << 7) | 0x57)
#define RUN_VSET_WORD(word)                                                                        \
    __asm__ volatile("li t4, 0x1234\nli t5, 4\nlla %0, 1f\n1: .word %2\nmv %1, t4"                 \
                     : "=&r"(pc), "=r"(rd)                                                         \
                     : "i"(word)                                                                   \
                     : "t0", "t1", "t2", "t4", "t5", "memory")

static void prepare_reserved_config(void)
{
    do_vsetvl(4, 0);
    write_vstart(1);
    csr_write(vcsr, 5);
    csr_write(mstatus, (csr_read(mstatus) & ~MSTATUS_VS) | VS_CLEAN);
    g_traps = 0;
}

static void reserved_vset_encodings(void)
{
    const unsigned reserved = VSET_T4(0x820u, 30);
    unsigned long pc, rd;

    prepare_reserved_config();
    RUN_VSET_WORD(reserved);
    check("reserved vset opcode trap count", g_traps, 1);
    check("reserved vset opcode cause", g_cause, 2);
    check("reserved vset opcode mepc", g_epc, pc);
    check("reserved vset opcode mtval", g_tval, reserved);
    check("reserved vset opcode preserves rd", rd, 0x1234);
    check("reserved vset opcode preserves vl", read_vl(), 4);
    check("reserved vset opcode preserves vtype", read_vtype(), ref_vtype(0));
    check("reserved vset opcode preserves vstart", read_vstart(), 1);
    check("reserved vset opcode preserves vcsr", csr_read(vcsr), 5);
    check("reserved vset opcode preserves vxsat", csr_read(vxsat), 1);
    check("reserved vset opcode preserves vxrm", csr_read(vxrm), 2);
    check("reserved vset opcode preserves vlenb", csr_read(vlenb), g_vlen / 8);
    check("reserved vset opcode preserves Clean VS", csr_read(mstatus) & MSTATUS_VS, VS_CLEAN);

    prepare_reserved_config();
    RUN_VSET_WORD(VSET_T4(0xe00u, 4)); /* vsetivli with zimm[9] */
    check("vsetivli reserved type does not trap", g_traps, 0);
    check_state("vsetivli reserved type writes rd=0", rd, 0, VILL);
    check("vsetivli reserved type dirties VS", csr_read(mstatus) & MSTATUS_VS, VS_DIRTY);

    prepare_reserved_config();
    RUN_VSET_WORD(VSET_T4(0x400u, 30)); /* vsetvli with zimm[10] */
    check("vsetvli reserved type does not trap", g_traps, 0);
    check_state("vsetvli reserved type writes rd=0", rd, 0, VILL);
    check("vsetvli reserved type dirties VS", csr_read(mstatus) & MSTATUS_VS, VS_DIRTY);
}

int main(void)
{
    unsigned long v;
    csr_write(mtvec, (unsigned long) vsetvl_trap_handler);

    /* VS Off: every form is an illegal instruction. */
    csr_clear(mstatus, MSTATUS_VS);
#define CHECK_OFF(op, insn)                                                                        \
    do {                                                                                           \
        unsigned long pc, before = g_traps;                                                        \
        g_cause = g_epc = ~0ul;                                                                    \
        __asm__ volatile("la %0, 1f\n1: " insn : "=r"(pc) : : "t4", "memory");                     \
        check(op " VS Off trap", g_traps - before, 1);                                             \
        check(op " illegal with VS Off", g_cause, 2);                                              \
        check(op " fault PC", g_epc, pc);                                                          \
    } while (0)
    CHECK_OFF("vsetvli", ".insn i 0x57, 7, t4, t5, 0x018");
    CHECK_OFF("vsetivli", ".insn i 0x57, 7, t4, x3, -1024");
    CHECK_OFF("vsetvl", ".insn r 0x57, 7, 0x40, t4, t5, t6");
#undef CHECK_OFF

    csr_set(mstatus, VS_INITIAL);
    __asm__ volatile("csrr %0, 0xC22" : "=r"(v));
#ifdef VEC_VLEN
    check("configured vlenb", v, VEC_VLEN / 8);
    if (!g_ok) {
        uart_printf("<<FAIL>>\n");
        for (;;) {
        }
    }
    g_vlen = VEC_VLEN;
#else
    g_vlen = v * 8;
#endif
    uart_printf("VLEN %lu\n", g_vlen);

    /* A vstart write also dirties VS. Isolate configuration with FS Off. */
    csr_clear(mstatus, MSTATUS_VS | (3ul << 13));
    csr_set(mstatus, 2ul << 9);
    unsigned long dirty_mask = MSTATUS_VS | (1ul << 63);
    check("Clean before vsetvl", csr_read(mstatus) & dirty_mask, 2ul << 9);
    unsigned long initial = do_vsetvl(3, 0x010);
    check("vsetvl sets Dirty and SD", csr_read(mstatus) & dirty_mask, dirty_mask);
    check_state("vsetvl from Clean", initial, 3, 0x010);

    /* Every vsew/vlmul/vta/vma value, then reserved high bits. */
    unsigned long checked = 0, grants = 0;
    for (unsigned long vt = 0; vt < 0x100; vt++) {
        unsigned long vlmax = ref_vlmax(vt);
        const unsigned long avls[] = {0,
                                      1,
                                      3,
                                      vlmax ? vlmax - 1 : 2,
                                      vlmax,
                                      vlmax + 1,
                                      vlmax * 2 + 5,
                                      ~0ul,
                                      vlmax ? vlmax * 2 - 1 : 0,
                                      vlmax * 2};
        /* Preserve the previous reserved and alternate-width sweeps. */
        unsigned count = g_vlen == 256 && vlmax ? 10 : 8;
        for (unsigned i = 0; i < count; i++) {
            write_vstart(1);
            unsigned long rd = do_vsetvl(avls[i], vt);
            if (g_vlen == 256)
                grants = (grants * 257 + vt) * 257 + rd;
            if (g_ok && rd != (vlmax ? min_ul(avls[i], vlmax) : 0))
                uart_printf("  avl %lx\n", avls[i]);
            unsigned long want = min_ul(avls[i], vlmax);
            int middle = avls[i] > vlmax && avls[i] < 2 * vlmax;
            unsigned long lo = middle ? (avls[i] + 1) / 2 : want;
            check("ISA vl interval", rd >= lo && rd <= want, 1);
            check_state("FROST maximum grant", rd, want, vt);
            if (middle) {
                unsigned long repeat = do_vsetvl(avls[i], vt);
                check("deterministic grant", repeat, rd);
                check_state("FROST repeat", repeat, want, vt);
            }
            checked++;
        }
    }
    const unsigned long reserved[] = {0x100, 0x118, 1ul << 31, 1ul << 62, VILL, VILL | 0x18};
    for (unsigned i = 0; i < sizeof(reserved) / sizeof(reserved[0]); i++) {
        unsigned long rd = do_vsetvl(5, reserved[i]);
        unsigned long want_vl = min_ul(5, ref_vlmax(reserved[i]));
        check_state("vsetvl reserved bits", rd, want_vl, reserved[i]);
        checked++;
    }
    uart_printf("vsetvl cases %lu\n", checked);
    if (g_vlen == 256)
        uart_printf("vsetvl grants %lx\n", grants);

    /* vsetvli e32, m1 (0x010) and e8, mf2 (0x007) with AVL in a register. */
    {
        unsigned long rd, avl = 3;
        __asm__ volatile(".insn i 0x57, 7, %0, %1, 0x010" : "=r"(rd) : "r"(avl) : "memory");
        check_state("vsetvli e32 m1", rd, min_ul(3, ref_vlmax(0x010)), 0x010);
        avl = 1000;
        __asm__ volatile(".insn i 0x57, 7, %0, %1, 0x007" : "=r"(rd) : "r"(avl) : "memory");
        check_state("vsetvli e8 mf2", rd, ref_vlmax(0x007), 0x007);
        /* tail and mask agnostic bits, e16 m4 (0x0CA) */
        __asm__ volatile(".insn i 0x57, 7, %0, %1, 0x0CA" : "=r"(rd) : "r"(avl) : "memory");
        check_state("vsetvli ta ma e16 m4", rd, min_ul(1000, ref_vlmax(0x0CA)), 0x0CA);
        /* reserved immediate bit 8 */
        __asm__ volatile(".insn i 0x57, 7, %0, %1, 0x110" : "=r"(rd) : "r"(avl) : "memory");
        check_state("vsetvli reserved bit", rd, 0, 0x110);
    }

    /* vsetivli: AVL 13 with e8 m1, AVL 31 with e64 m2; bits 31:30 set. */
    {
        unsigned long rd;
        __asm__ volatile(".insn i 0x57, 7, %0, x13, %1" : "=r"(rd) : "i"(0x000 - 0x400) : "memory");
        check_state("vsetivli 13 e8 m1", rd, min_ul(13, ref_vlmax(0x000)), 0x000);
        __asm__ volatile(".insn i 0x57, 7, %0, x31, %1" : "=r"(rd) : "i"(0x019 - 0x400) : "memory");
        check_state("vsetivli 31 e64 m2", rd, min_ul(31, ref_vlmax(0x019)), 0x019);
        __asm__ volatile(".insn i 0x57, 7, %0, x0, %1" : "=r"(rd) : "i"(0x010 - 0x400) : "memory");
        check_state("vsetivli 0", rd, 0, 0x010);
    }

    /* rs1 = x0, rd != x0: vl = VLMAX. */
    {
        unsigned long rd;
        __asm__ volatile(".insn i 0x57, 7, %0, x0, 0x011" : "=r"(rd)::"memory");
        check_state("vsetvli rd, x0 e32 m2", rd, ref_vlmax(0x011), 0x011);
    }

    /* Portable keep-vl form, e32,m1 and e16,mf2 have the same VLMAX. */
    check_state("keep setup", do_vsetvl(3, 0x010), 3, 0x010);
    __asm__ volatile(".insn i 0x57, 7, x0, x0, 0x00f" ::: "memory");
    check("keep vl", read_vl(), 3);
    check("keep e16 mf2", read_vtype(), ref_vtype(0x00f));

    /* FROST policy for reserved x0,x0 changes of VLMAX. */
    {
        unsigned long rd;
        __asm__ volatile(".insn i 0x57, 7, %0, x0, 0x013" : "=r"(rd)::"memory"); /* e32 m8 */
        unsigned long big = ref_vlmax(0x013);
        check_state("FROST keep setup", rd, big, 0x013);
        __asm__ volatile(".insn i 0x57, 7, x0, x0, 0x010" ::: "memory"); /* e32 m1 */
        check("keep shrinks vl", read_vl(), min_ul(big, ref_vlmax(0x010)));
        check("keep vtype", read_vtype(), ref_vtype(0x010));
        __asm__ volatile(".insn i 0x57, 7, x0, x0, 0x013" ::: "memory");
        check("keep holds vl", read_vl(), ref_vlmax(0x010));
        /* keep with an illegal vtype gives vl 0 and vill */
        __asm__ volatile(".insn i 0x57, 7, x0, x0, 0x024" ::: "memory");
        check("keep with vill", read_vl(), 0);
        check("keep with vill vtype", read_vtype(), VILL);
    }

    /* A dependent use of rd, and back-to-back configuration. */
    {
        unsigned long sum, e16, e8, e64;
        __asm__ volatile(".insn i 0x57, 7, t3, %4, 0x008\n" /* e16 m1 */
                         ".insn i 0x57, 7, t4, %4, 0x000\n" /* e8 m1 */
                         ".insn i 0x57, 7, t5, %4, 0x018\n" /* e64 m1 */
                         "add %0, t3, t4\n"
                         "add %0, %0, t5\n"
                         "mv %1, t3\n"
                         "mv %2, t4\n"
                         "mv %3, t5\n"
                         : "=&r"(sum), "=r"(e16), "=r"(e8), "=r"(e64)
                         : "r"(1000ul)
                         : "t3", "t4", "t5", "memory");
        check("back-to-back t3", e16, ref_vlmax(0x008));
        check("back-to-back t4", e8, ref_vlmax(0x000));
        check("back-to-back t5", e64, ref_vlmax(0x018));
        check("dependent rd sum", sum, ref_vlmax(0x008) + ref_vlmax(0x000) + ref_vlmax(0x018));
        check("last vtype wins", read_vtype(), ref_vtype(0x018));
    }

    /* The register fields that are immediates in vsetvli (bits 24:20, part of
     * vtypei) and vsetivli (bits 19:15, the AVL) must not make the instruction
     * wait for that register. Here they name s3 (x19). An older divide keeps
     * the s3 write in the ROB while nine compressed nops give it time to
     * broadcast its result before the configuration instruction dispatches.
     * Drain earlier operations first so that no older producer can delay
     * this broadcast into or past the dispatch cycle.
     * Align each divide to a 32-byte I-cache line so a refill cannot split
     * the sequence. The consumer starts at byte 24, leaving room for a full
     * eight-byte fetch in the same line. */
    {
        unsigned long rd, q;
        __asm__ volatile("fence.i\n"
                         "li t1, 1000000007\n"
                         "li t2, 3\n"
                         ".balign 32\n"
                         "div %1, t1, t2\n"
                         "vsetvli_producer:\n"
                         "c.li s3, 1\n"
                         ".rept 9\n"
                         "c.nop\n"
                         ".endr\n"
                         "vsetvli_consumer:\n"
                         ".insn i 0x57, 7, %0, x0, 0x013\n" /* vsetvli rd, x0, e32 m8 */
                         : "=r"(rd), "=&r"(q)
                         :
                         : "t1", "t2", "s3", "memory");
        check_state(
            "vsetvli behind a done producer of its vtypei bits", rd, ref_vlmax(0x013), 0x013);
        __asm__ volatile("fence.i\n"
                         "li t1, 1000000007\n"
                         "li t2, 3\n"
                         ".balign 32\n"
                         "div %1, t1, t2\n"
                         "vsetivli_producer:\n"
                         "c.li s3, 1\n"
                         ".rept 9\n"
                         "c.nop\n"
                         ".endr\n"
                         "vsetivli_consumer:\n"
                         ".insn i 0x57, 7, %0, x19, %2\n" /* vsetivli rd, 19, e32 m1 */
                         : "=r"(rd), "=&r"(q)
                         : "i"(0x010 - 0x400)
                         : "t1", "t2", "s3", "memory");
        check_state("vsetivli behind a done producer of its AVL bits",
                    rd,
                    min_ul(19, ref_vlmax(0x010)),
                    0x010);
    }

    check("VS Dirty after vsetvl", csr_read(mstatus) & MSTATUS_VS, VS_DIRTY);
    check("no other traps", g_traps, 3);
    reserved_vset_encodings();
#if defined(FROST_VECTOR_ZVVM_STATE) && FROST_VECTOR_ZVVM_STATE
    /* Zvvm 0.9.0 vtype sequence and traps for disabled instruction groups. */
    {
        unsigned long rd;
        __asm__ volatile(".insn i 0x57, 7, %0, x0, 0x010" : "=r"(rd)::"memory");
        check("zvvm seq 1", read_vtype(), 0x1000000000000010ul);
        do_vsetvl(4, 0x6c00000000000010ul);
        check("zvvm seq 2", read_vtype(), 0x1c00000000000010ul);
        __asm__ volatile(".insn i 0x57, 7, %0, x1, %1" : "=r"(rd) : "i"(0x00f - 0x400) : "memory");
        check("zvvm seq 3", read_vtype(), 0x2c0000000000000ful);
        do_vsetvl(4, (1ul << 56) | 0x10ul);
        check("zvvm seq 4", read_vtype(), VILL);
        __asm__ volatile(".insn i 0x57, 7, %0, x0, 0x000" : "=r"(rd)::"memory");
        check("zvvm seq 5", read_vtype(), 0x3000000000000000ul);
        do_vsetvl(4, 0x0600000000000010ul);
        check("zvvm seq 6", read_vtype(), 0x1600000000000010ul);
        do_vsetvl(4, (1ul << 8) | 0x10ul);
        check("zvvm seq 7", read_vtype(), VILL);
        __asm__ volatile(".insn i 0x57, 7, %0, x0, 0x010" : "=r"(rd)::"memory");
        check("zvvm seq 8", read_vtype(), 0x1000000000000010ul);

        /* Check precise traps for disabled groups and execute the same compute
         * probes when their groups are enabled. */
#define CHECK_ZVVM_TRAP(label, word)                                                               \
    do {                                                                                           \
        unsigned long pc, before = g_traps;                                                        \
        g_cause = g_epc = g_tval = ~0ul;                                                           \
        __asm__ volatile("lla %0, 1f\n1: .word %1" : "=r"(pc) : "i"(word) : "memory");             \
        check(label " traps", g_traps - before, 1);                                                \
        check(label " cause", g_cause, 2);                                                         \
        check(label " epc", g_epc, pc);                                                            \
        check(label " tval", g_tval, (unsigned long) (word));                                      \
    } while (0)
#define CHECK_ZVVM_EXEC(label, word)                                                               \
    do {                                                                                           \
        unsigned long before = g_traps;                                                            \
        __asm__ volatile(".word %0" : : "i"(word) : "memory");                                     \
        check(label " executes", g_traps - before, 0);                                             \
    } while (0)
        /* Use vd=v16 (0x857) so VLEN 512 isolates decode disable from alignment traps. */
#if !(defined(FROST_VECTOR_ZVVM_INT) && FROST_VECTOR_ZVVM_INT)
        CHECK_ZVVM_TRAP("vwmmacc.vv", 0xe6410857u);
        CHECK_ZVVM_TRAP("vqmmacc.vv", 0xea410857u);
        CHECK_ZVVM_TRAP("v8wmmacc.vv", 0xee410857u);
#else
        CHECK_ZVVM_EXEC("vwmmacc.vv", 0xe6410857u);
        CHECK_ZVVM_EXEC("vqmmacc.vv", 0xea410857u);
        CHECK_ZVVM_EXEC("v8wmmacc.vv", 0xee410857u);
#endif
        /* Enable FS (Initial) for OPFVV and set both input format bits with e32/m1. */
        csr_set(mstatus, 1ul << 13);
        do_vsetvl(4, 0x0600000000000010ul);
        check("zvvm bf16 vtype", read_vtype(), 0x1600000000000010ul);
#if !(defined(FROST_VECTOR_ZVVM_BF16) && FROST_VECTOR_ZVVM_BF16)
        CHECK_ZVVM_TRAP("vfwmmacc.vv", 0x56411857u);
#else
        CHECK_ZVVM_EXEC("vfwmmacc.vv", 0x56411857u);
#endif
#if !(defined(FROST_VECTOR_ZVVM_TILE) && FROST_VECTOR_ZVVM_TILE)
        CHECK_ZVVM_TRAP("vmtl.v", 0x12b57107u);
        CHECK_ZVVM_TRAP("vmts.v", 0x12b57127u);
        CHECK_ZVVM_TRAP("vmttl.v", 0x16b57107u);
        CHECK_ZVVM_TRAP("vmtts.v", 0x16b57127u);
#endif
#undef CHECK_ZVVM_EXEC
#undef CHECK_ZVVM_TRAP
    }
#endif

    uart_printf(g_ok ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;) {
    }
    return 0;
}
