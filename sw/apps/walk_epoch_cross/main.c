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
static volatile word *const __attribute__((unused)) param = (volatile word *) PARAMS;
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

static __attribute__((unused)) void copy_out(volatile word *to, word from, unsigned n)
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

#if RVA23_SLICE == 0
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

#endif

/* ---- Q6b: one logical region through the end of an L0 table ---- */
static __attribute__((unused)) word napot(word region, word flags)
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

#if RVA23_SLICE == 0 || RVA23_SLICE == 2
static void napot_setup(word region, word flags)
{
    for (unsigned i = 0; i < 16; ++i)
        pt[496 + i] = napot(region, flags);
    param[32] = NB;
    param[33] = NB + 15 * 4096ul;
    param[34] = NN;
}
#endif

#if RVA23_SLICE == 0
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
#endif

#if RVA23_SLICE == 2
/* ---- Q6b slice 2: invalidation forms. Form f of op_inval_f, region A to B or back ---- */
static char *const op_inval[8] = {
    op_inval_0, op_inval_1, op_inval_2, op_inval_3, op_inval_4, op_inval_5, op_inval_6, op_inval_7};

static void q6b_inval(unsigned form, unsigned back)
{
    const word from = back ? NAPOT_B : NAPOT_A, to = back ? NAPOT_A : NAPOT_B;
    begin(620, 2 * form + back, REC(56));
    poison_result();
    baseline(0);
    napot_setup(from, 0xcf);
    param[0] = (word) &pt[496];
    for (unsigned i = 0; i < 16; ++i)
        param[1 + i] = napot(to, 0xcf);
    param[17] = 1;
    activate(ROOT, 1, MENV);
    enter(RESULT, PARAMS, LIST, POISON, (word) op_inval[form], 1);
    copy_out(payload + 20, RESULT, 40);
    for (unsigned i = 0; i < 16; ++i)
        payload[60 + i] = pt[496 + i];
    finish();
}
/* A user load through the root the invalidations left in place: the last trial runs in U mode, as
 * the harness requires one user instruction per boot. */
static void q6b_user(void)
{
    begin(621, 0, REC(4));
    poison_result();
    baseline(0);
    pt[5] = LEAF(SENT_PA) | RW;
    *DATA(SENT_PA) = SENTINEL;
    activate(ROOT, 1, MENV);
    enter(OUT, 0, 0, SENT_VA, U(op_tag), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    q[1] = csr_read(satp);
    q[2] = csr_read(0x10a);
    q[3] = POISON;
    finish();
}
#endif

#if RVA23_SLICE == 1
/* ---- Q6a slice 1: ASIDs 0, 1 and 511, raw ASID bits above the implemented width ---- */
static void q6a_asid(unsigned p)
{
    /* ASID written at steps 1 to 3 and the ASID the step-3 SFENCE.VMA names. Only 9 bits are
     * implemented: 0xfe01 and 0x8002 keep nothing above them. */
    static const word asid[3][4] = {
        {0, 511, 0, 0},
        {511, 0, 511, 511},
        {0xfe01, 0x8002, 0xfe01, 1},
    };
    begin(610, p, REC(20));
    poison_result();
    baseline(0);
    param[0] = 0;
    param[1] = SATP(RT(1), asid[p][0]);
    param[2] = SATP(RT(2), asid[p][1]);
    param[3] = SATP(RT(2), asid[p][2]);
    param[4] = 0;
    param[5] = asid[p][3];
    csr_write(0x10a, MENV);
    csr_write(satp, 0);
    sync_pages();
    enter(RESULT, PARAMS, 0, POISON, (word) op_roots, 1);
    copy_out(payload + 20, RESULT, 20);
    finish();
}

/* ---- Q6a slice 1: canonical edges and leaf sizes. One user load per virtual address. ---- */
#define EDGE_ROOT RT(6)
#define EP(i) (RT(7) + 0x1000ul * (i))
#define EDGES 10

static const word edge_va[EDGES] = {
    0x3ffffffff8ul,       /* top of the positive half: three levels, last slot of each */
    0xffffffc000000000ul, /* bottom of the negative half */
    0xfffffffffffffff8ul, /* top of the address space */
    0x4000000000ul,       /* bit 38 set, upper bits clear: not canonical */
    0xffffffbffffffff8ul, /* bit 38 clear, upper bits set: not canonical */
    0x0ul,                /* a supervisor-only gigapage */
    0xc2001000ul,         /* 1 GiB leaf, aligned */
    0x140001000ul,        /* 1 GiB leaf, PPN[1] not zero */
    0x1c0201000ul,        /* 2 MiB leaf, aligned */
    0x1c0401000ul,        /* 2 MiB leaf, PPN[0] not zero */
};

static word edge_mark(unsigned n)
{
    return SEED + 0x1000000ul * (n + 1) + 0x33;
}

/* root[slot] -> level-1 table [j1] -> level-0 table [j0] -> user page with a marker at off */
static void edge_chain(word slot, unsigned n, word j1, word j0, word off)
{
    const word l1 = EP(3 * n), l0 = EP(3 * n + 1), data = EP(3 * n + 2);
    clear_page(l1);
    clear_page(l0);
    clear_page(data);
    DATA(EDGE_ROOT)[slot] = LEAF(l1) | 1;
    DATA(l1)[j1] = LEAF(l0) | 1;
    DATA(l0)[j0] = LEAF(data) | RW;
    *DATA(data + off) = edge_mark(n);
}

/* tables() keeps the user-text alias in root slot 4 (BRAM) or 6 (DDR): slots 3, 5 and 7 are free */
static void edge_setup(void)
{
    tables(EDGE_ROOT, PRIVPG, RESULT);
    edge_chain(255, 0, 511, 511, 0xff8);
    edge_chain(256, 1, 0, 0, 0);
    edge_chain(511, 2, 511, 511, 0xff8);
    DATA(EDGE_ROOT)[3] = LEAF(0x80000000ul) | RW;
    DATA(EDGE_ROOT)[5] = LEAF(0x80200000ul) | RW;
    clear_page(EP(9));
    DATA(EDGE_ROOT)[7] = LEAF(EP(9)) | 1;
    DATA(EP(9))[1] = LEAF(0x82000000ul) | RW;
    DATA(EP(9))[2] = LEAF(0x82001000ul) | RW;
}

static void q6a_edge(unsigned p)
{
    begin(611, p, REC(4));
    poison_result();
    baseline(0);
    activate(EDGE_ROOT, 1, MENV);
    enter(OUT, 0, 0, edge_va[p], U(op_tag), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    q[1] = csr_read(satp);
    q[2] = csr_read(0x10a);
    q[3] = POISON;
    finish();
}
#endif

#if RVA23_SLICE == 3
/* ---- Q6d slice 3: a user load through each leaf flag variant, then tagged pointers ---- */
#define VARIANTS 20
#define VAR_PA 0x81350000ul
#define VAR_VA(v) (WINDOW + 0x1000ul * (16 + (v)))
#define VAR_MARK 0x76617269616e7430ul

static const word var_flags[VARIANTS] = {
    0x1d7, /* RSW 1 is ignored */
    0x2d7, /* RSW 2 */
    0x3d7, /* RSW 3 */
    0x097, /* accessed clear: Svade faults */
    0x057, /* dirty clear: a load does not need it */
    0x0d5, /* write without read is reserved */
    0x0d9, /* execute only: no load without MXR */
    0x0c7, /* no U bit */
    0x0d6, /* not valid */
    0xd7ul | 1ul << 54,
    0xd7ul | 1ul << 55,
    0xd7ul | 1ul << 56,
    0xd7ul | 1ul << 57,
    0xd7ul | 1ul << 58,
    0xd7ul | 1ul << 59,
    0xd7ul | 1ul << 60,
    0xd7ul | 3ul << 61, /* PBMT 3 is reserved */
    0xd7ul | 1ul << 63, /* N set on a PPN that is not 0b1000 in its low bits */
    0x0df,              /* read, write, execute */
    0x0db,              /* read, execute */
};

static void variant_setup(void)
{
    for (unsigned v = 0; v < VARIANTS; ++v)
        pt[16 + v] = LEAF(VAR_PA) | var_flags[v];
    *DATA(VAR_PA) = VAR_MARK;
}

static void q6d_variant(unsigned v)
{
    begin(630, v, REC(4));
    poison_result();
    baseline(0);
    activate(ROOT, 1, MENV);
    enter(OUT, 0, 0, VAR_VA(v), U(op_tag), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    q[1] = csr_read(satp);
    q[2] = csr_read(0x10a);
    q[3] = POISON;
    finish();
}

/* PMLEN 7 with tags other than slice 0's (all ones, alternating), then PMLEN 16 the same way */
static void q6d_tag(unsigned p)
{
    static const word tag[4] = {0x7ful << 57, 0x2aul << 57, 0xa5c3ul << 48, 0x5a5aul << 48};
    const word env = MENV | ((p < 2 ? 2ul : 3ul) << 32);
    begin(631, p, REC(4));
    poison_result();
    baseline(0);
    activate(ROOT, 1, env);
    enter(OUT, 0, 0, tag[p] | VAR_VA(0), U(op_tag), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    q[1] = csr_read(satp);
    q[2] = csr_read(0x10a);
    q[3] = POISON;
    csr_write(0x10a, MENV);
    finish();
}
#endif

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
#if RVA23_SLICE == 0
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
#elif RVA23_SLICE == 1
    edge_setup();
    for (unsigned p = 0; p < 3; ++p)
        q6a_asid(p);
    for (unsigned p = 0; p < EDGES; ++p)
        q6a_edge(p);
#elif RVA23_SLICE == 2
    for (unsigned form = 0; form < 8; ++form) {
        q6b_inval(form, 0);
        q6b_inval(form, 1);
    }
    q6b_user();
#elif RVA23_SLICE == 3
    variant_setup();
    for (unsigned v = 0; v < VARIANTS; ++v)
        q6d_variant(v);
    for (unsigned p = 0; p < 4; ++p)
        q6d_tag(p);
#endif
    publish();
}
