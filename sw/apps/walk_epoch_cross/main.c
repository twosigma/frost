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

/* Sv39 table publication, invalidation and permission repair across Bare, supervisor and machine
 * returns. Every case runs one probe and one record. The checker rebuilds every page table, pad and
 * expected word in Python and orders the retirements of the labeled sites. */
#include "layout.h"

static volatile word *pt; /* leaf table of ROOT: the window pages and the 64 KiB region */
static volatile word *const param = (volatile word *) PARAMS;
volatile word hop[16];
static volatile word adrec[24];
static word hop_alt;

#define PUT16(pa, v) (*(volatile uint16_t *) (word) (pa) = (uint16_t) (v))
#define PUT32(pa, v) (*(volatile uint32_t *) (word) (pa) = (uint32_t) (v))
#define CBO_FLUSH(pa)                                                                              \
    __asm__ volatile(                                                                              \
        ".option push\n.option arch,+zicbom\ncbo.flush (%0)\nfence rw,rw\n.option pop" ::"r"(pa)   \
        : "memory")
#define PAGE(pa) ((volatile word *) (word) (pa))

static void copy_out(volatile word *to, word from, unsigned n)
{
    for (unsigned i = 0; i < n; ++i)
        to[i] = *DATA(from + 8 * i);
}

static void clear_page(word pa)
{
    for (unsigned i = 0; i < 512; ++i)
        PAGE(pa)[i] = 0;
}

/* Every trial starts from the same privilege stack: all enables, previous-enable and previous-
 * privilege bits clear (or the three interrupt-enable bits set for p), MPRV clear. */
static void baseline(unsigned p)
{
    csr_clear(mstatus, 0x19aa | 0x20000);
    if (p)
        csr_set(mstatus, 0xa2);
}

/* addi t3, zero, mark ; ret */
static void pad(word pa, unsigned mark)
{
    PUT32(pa, 0xe13 | (mark << 20));
    PUT32(pa + 4, 0x00008067);
}

static word canary(unsigned i)
{
    return 0xc0de5a5a00000000ul + i;
}

/* The pages behind the stable instruction/data pair: view 0 is the Bare identity. */
static const unsigned mark[3] = {0x11, 0x2a, 0x3b};
static word view_data(unsigned v)
{
    return SEED + 0x0101010100ul * (v + 1) + 0x7;
}

static void build_views(void)
{
    for (unsigned v = 0; v < 3; ++v) {
        pad(VIEW_CODE(v), mark[v]);
        *DATA(VIEW_DATA(v)) = view_data(v);
    }
}

/* A root whose mapping of VI and VD leads to view v, the rest of the DDR identity-mapped. */
static void root_view(word root, unsigned v)
{
    const word mid2 = root + 0x5000, l0 = root + 0x6000;
    tables(root, PRIVPG, RESULT);
    clear_page(mid2);
    clear_page(l0);
    for (unsigned k = 0; k < 512; ++k)
        DATA(mid2)[k] = LEAF(0x80000000ul + (word) k * 0x200000ul) | 0xcf;
    DATA(mid2)[(VI >> 21) & 511] = LEAF(l0) | 1;
    DATA(l0)[(VI >> 12) & 511] = LEAF(VIEW_CODE(v)) | 0x4b;
    DATA(l0)[(VD >> 12) & 511] = LEAF(VIEW_DATA(v)) | 0xc7;
    DATA(root)[2] = LEAF(mid2) | 1;
}

static void poison_result(void)
{
    for (unsigned i = 0; i < 0xe0; ++i)
        DATA(RESULT)[i] = POISON;
}

/* ---- the machine hop and the supervisor dispatcher ---- */
void on_m(void)
{
    hop[0] = csr_read(scause);
    hop[1] = csr_read(sepc);
    hop[2] = csr_read(stval);
    hop[3] = csr_read(sstatus);
    hop[4] = csr_read(mcause);
    hop[5] = csr_read(mepc);
    hop[6] = csr_read(mtval);
    hop[7] = csr_read(mstatus);
    word ok = 1;
    for (unsigned i = 0; i < 8; ++i)
        ok &= *DATA(S_CANARY + 8 * i) == canary(i);
    hop[8] = ok;
    hop[9] = csr_read(satp);
    csr_write(satp, hop_alt);
    hop[10] = csr_read(satp);
    ++entries;
}

word on_s(void)
{
    if (id == 603 && phase < 2) {
        if (!entries) {
            remember(&s_frame);
            entries = 1;
            for (unsigned i = 0; i < 8; ++i)
                *DATA(S_CANARY + 8 * i) = canary(i);
            return 2;
        }
        ++entries;
        return 0;
    }
    if (id == 602) {
        if (!entries) {
            remember(&s_frame);
            entries = 1;
            for (unsigned i = 0; i < 16; ++i)
                adrec[i] = pt[496 + i];
            adrec[16] = *DATA(NAPOT_A + 5 * 4096 + OFF_DATA);
            for (unsigned i = 0; i < 16; ++i)
                pt[496 + i] |= phase ? 0x80ul : 0x40ul;
            __asm__ volatile("fence rw,rw\nsfence.vma" ::: "memory");
            return 1;
        }
        ++entries;
        return 0;
    }
    return 0;
}

/* ---- Q6a: legal root changes and absent modes ---- */
static void q6a_roots(void)
{
    begin(600, 0, REC(20));
    poison_result();
    baseline(0);
    param[0] = 0;
    param[1] = SATP(RT(1), 1);
    param[2] = SATP(RT(2), 2);
    param[3] = SATP(RT(2), 1);
    param[4] = 0;
    param[5] = 1;
    csr_write(0x10a, MENV);
    csr_write(satp, 0);
    sync_pages();
    enter(RESULT, PARAMS, 0, POISON, (word) op_roots, 1);
    copy_out(payload + 20, RESULT, 20);
    finish();
}

static void q6a_mode(unsigned p)
{
    begin(600, 1 + p, REC(10));
    poison_result();
    baseline(0);
    if (p) {
        param[0] = (9ul << 60) | (0x1fful << 44) | 0x81040;
        param[1] = (10ul << 60) | (0x0aaul << 44) | 0x81050;
        activate(RT(1), 1, MENV);
    } else {
        param[0] = (9ul << 60) | (0x155ul << 44) | 0x81020;
        param[1] = (10ul << 60) | (0x002ul << 44) | 0x81030;
        csr_write(0x10a, MENV);
        csr_write(satp, 0);
        sync_pages();
    }
    enter(RESULT, PARAMS, 0, POISON, (word) op_mode, 1);
    copy_out(payload + 20, RESULT, 10);
    finish();
}

/* ---- Q6b: one logical region through the end of an L0 table ---- */
static word napot(word region, word flags)
{
    return ((((region >> 12) & ~0xful) | 8) << 10) | (1ul << 63) | flags;
}

static word napot_data(unsigned v, unsigned i)
{
    return SEED + 0x1000000ul * v + 0x100ul * i + 0x11;
}

static uint32_t napot_vec(unsigned v, unsigned i, unsigned j)
{
    return 0xa0000000u | (v << 20) | (i << 8) | j;
}

static void napot_fill(word base, unsigned v)
{
    for (unsigned i = 0; i < 16; ++i) {
        const word page = base + 4096ul * i;
        pad(page, 0x100 * v + i);
        *DATA(page + OFF_DATA) = napot_data(v, i);
        for (unsigned j = 0; j < 4; ++j)
            PUT32(page + OFF_VEC + 4 * j, napot_vec(v, i, j));
    }
}

static void napot_static(void)
{
    napot_fill(NAPOT_A, 1);
    napot_fill(NAPOT_B, 2);
    pad(NEIGHBOR, 0x7f1);
    *DATA(NEIGHBOR + OFF_DATA) = SEED + 0x77;
    for (unsigned j = 0; j < 4; ++j)
        PUT32(NEIGHBOR + OFF_VEC + 4 * j, 0xb0000000u | j);
    clear_page(NEIGHBOR_TABLE);
    DATA(NEIGHBOR_TABLE)[0] = LEAF(NEIGHBOR) | 0xcf;
    DATA(ROOT + 4096)[1] = LEAF(NEIGHBOR_TABLE) | 1;
}

static void napot_setup(word region, word flags)
{
    for (unsigned i = 0; i < 16; ++i)
        pt[496 + i] = napot(region, flags);
    param[32] = NB;
    param[33] = NB + 15 * 4096ul;
    param[34] = NN;
}

static void q6b_read(void)
{
    begin(601, 0, REC(28));
    poison_result();
    baseline(0);
    napot_setup(NAPOT_A, 0xcf);
    activate(ROOT, 1, MENV);
    enter(RESULT, LIST, 0, POISON, (word) op_napot_read, 1);
    copy_out(payload + 20, RESULT, 28);
    finish();
}

static void q6b_change(unsigned local)
{
    begin(601, 1 + local, REC(56));
    poison_result();
    baseline(0);
    napot_setup(NAPOT_A, 0xcf);
    param[0] = (word) &pt[496];
    for (unsigned i = 0; i < 16; ++i)
        param[1 + i] = napot(NAPOT_B, 0xcf);
    param[17] = 1;
    activate(ROOT, 1, MENV);
    enter(RESULT, PARAMS, LIST, POISON, (word) (local ? op_napot_local : op_napot_change), 1);
    copy_out(payload + 20, RESULT, 40);
    for (unsigned i = 0; i < 16; ++i)
        payload[60 + i] = pt[496 + i];
    finish();
}

/* ---- Q6b: Svade. Hardware never updates A or D, the handler repairs all sixteen entries. ---- */
static void q6b_ad(unsigned p)
{
    const word env = STCE | PBMTE | ADUE | 0xf0; /* ADUE is attempted, PBMTE and STCE preserved */
    begin(602, p, REC(40));
    poison_result();
    baseline(0);
    napot_setup(NAPOT_A, p ? 0x4f : 0x8f);
    activate(ROOT, 1, MENV);
    csr_write(0x30a, env);
    volatile word *q = payload + 20;
    q[0] = env;
    q[1] = csr_read(0x30a);
    for (unsigned i = 0; i < 24; ++i)
        adrec[i] = POISON;
    enter(RESULT,
          NB + 5 * 4096ul,
          0x7e57da7a7e57da7aul,
          POISON,
          (word) (p ? op_ad_store : op_ad_load),
          1);
    for (unsigned i = 0; i < 17; ++i)
        q[2 + i] = adrec[i];
    for (unsigned i = 0; i < 16; ++i)
        q[19 + i] = pt[496 + i];
    q[35] = *DATA(RESULT);
    q[36] = *DATA(NAPOT_A + 5 * 4096 + OFF_DATA);
    csr_write(0x30a, STCE | 0xf0);
    finish();
}

/* ---- Q6c and Q6d: older fault, nested supervisor/machine return, state ledger ---- */
#define NEWVAL 0x6e65772d70613031ul
static void q6c_nested(unsigned p)
{
    begin(603, p, REC(20));
    poison_result();
    pt[5] = LEAF(SENT_PA) | RW;
    pt[8] = 0;
    *DATA(SENT_PA) = SENTINEL;
    *DATA(SENT_PA + 8) = POISON;
    *DATA(NEW_PA) = NEWVAL;
    *DATA(NEW_PA + 8) = POISON;
    hop_alt = SATP(RT(3), 1);
    for (unsigned i = 0; i < 16; ++i)
        hop[i] = POISON;
    baseline(p);
    activate(ROOT, 1, MENV);
    CBO_FLUSH(&pt[8]);
    enter(OUT, LOAD_VA, SENT_VA, POISON, U(op_nested), 0);
    volatile word *q = payload + 20;
    q[0] = primary.x[14];
    q[1] = s_frame.x[14];
    q[2] = primary.x[20];
    q[3] = s_frame.x[20];
    q[4] = *DATA(SENT_PA + 8);
    q[5] = hop[0];
    q[6] = hop[2];
    q[7] = hop[3];
    q[8] = hop[4];
    q[9] = hop[6];
    q[10] = hop[7];
    q[11] = hop[8];
    q[12] = hop[9];
    q[13] = hop[10];
    q[14] = m_before;
    q[15] = s_before;
    q[16] = csr_read(satp);
    q[17] = *DATA(NEW_PA + 8);
    q[18] = hop[1];
    q[19] = hop[5];
    finish();
}

static void q6c_split(void)
{
    begin(603, 2, REC(9));
    poison_result();
    baseline(0);
    clear_page(XPAGE1);
    clear_page(XPAGE2);
    PUT16(XPAGE1 + 4092, 0x0001);
    PUT16(XPAGE1 + 4094, 0x0e13);
    PUT16(XPAGE2, 0x0440);
    PUT16(XPAGE2 + 2, 0x8082);
    pt[6] = LEAF(XPAGE1) | RX;
    pt[7] = LEAF(XPAGE2) | RW;
    activate(ROOT, 1, MENV);
    enter(OUT, WINDOW + 6 * 4096 + 4092, 0, POISON, U(op_split), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    copy_out(q + 1, XPAGE1 + 4064, 4);
    copy_out(q + 5, XPAGE2, 4);
    finish();
}

static void q6d_return(void)
{
    begin(604, 0, REC(4));
    poison_result();
    csr_clear(mstatus, 0x19aa | 0x20000);
    csr_set(mstatus, 0x80);
    volatile word *q = payload + 20;
    q[0] = csr_read(mstatus);
    q[1] = mm_round();
    q[2] = q[3] = POISON;
    csr_clear(mstatus, 0x19aa | 0x20000);
    activate(ROOT, 1, MENV);
    enter(OUT, 0, 0, POISON, U(u_begin), 0);
    finish();
}

/* A supervisor-only region refuses a user load that follows a good user load. */
static void q6d_deny(void)
{
    begin(604, 1, REC(4));
    poison_result();
    baseline(0);
    napot_setup(NAPOT_A, 0xcf);
    pt[5] = LEAF(SENT_PA) | RW;
    *DATA(SENT_PA) = SENTINEL;
    activate(ROOT, 1, MENV);
    enter(OUT, SENT_VA, NB + 3 * 4096ul + OFF_DATA, POISON, U(op_deny), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    q[1] = *DATA(RESULT + 8);
    q[2] = s_frame.x[15];
    q[3] = s_frame.x[14];
    finish();
}

/* Pointer masking right after a root change: the tagged load must reach the new root's page. */
static void q6d_pmm(unsigned p)
{
    const word env = MENV | (p ? 0 : 2ul << 32);
    begin(605, p, REC(4));
    poison_result();
    baseline(0);
    activate(RT(4), 3, env);
    activate(RT(5), 4, env);
    enter(OUT, 0, 0, (0x5aul << 57) | PMM_VA, U(op_tag), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    q[1] = csr_read(satp);
    q[2] = csr_read(0x10a);
    q[3] = POISON;
    csr_write(0x10a, MENV);
    finish();
}

extern char walk_m_entry[];

/* Everything that no case rewrites is built once per boot. */
static void setup(void)
{
    pt = tables(ROOT, PRIVPG, RESULT);
    build_views();
    root_view(RT(1), 1);
    root_view(RT(2), 2);
    napot_static();
    volatile word *alt = tables(RT(3), PRIVPG, RESULT);
    alt[5] = LEAF(SENT_PA) | RW;
    alt[8] = LEAF(NEW_PA) | RW;
    volatile word *x = tables(RT(4), PRIVPG, RESULT), *y = tables(RT(5), PRIVPG, RESULT);
    x[9] = LEAF(PMM_PX) | RW;
    y[9] = LEAF(PMM_PY) | RW;
    *DATA(PMM_PX) = 0x70782d6f6c643031ul;
    *DATA(PMM_PY) = 0x70792d6e65773032ul;
}

int main(void)
{
    init(RVA23_SUCCESSOR, DELEG | 0x10a0);
    csr_write(mtvec, (word) walk_m_entry);
    setup();
    q6a_roots();
    q6a_mode(0);
    q6a_mode(1);
    q6b_read();
    q6b_change(0);
    q6b_change(1);
    q6b_ad(0);
    q6b_ad(1);
    q6c_nested(0);
    q6c_nested(1);
    q6c_split();
    q6d_return();
    q6d_deny();
    q6d_pmm(0);
    q6d_pmm(1);
    publish();
}
