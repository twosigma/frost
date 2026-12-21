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


#include "layout.h"

static volatile word *pt;
static volatile word *const param = (volatile word *) PARAMS;

#define PUT16(pa, v) (*(volatile uint16_t *) (pa) = (uint16_t) (v))
#define PUT32(pa, v) (*(volatile uint32_t *) (pa) = (uint32_t) (v))
#define CBO_FLUSH(pa)                                                                              \
    __asm__ volatile(                                                                              \
        ".option push\n.option arch,+zicbom\ncbo.flush (%0)\nfence rw,rw\n.option pop" ::"r"(pa)   \
        : "memory")
#define MENV 0xf0ul
#define PBMTE (1ul << 62)

/* Independent re-encodings of the generated parcels. The checker rebuilds the same words in Python
 * and ref_images holds assembler output for the distances used here. */
static uint16_t c_li(unsigned rd, unsigned imm)
{
    return 0x4001 | (rd << 7) | ((imm & 31) << 2);
}

static uint16_t c_jr(unsigned rs)
{
    return 0x8002 | (rs << 7);
}

static uint16_t c_j(int off)
{
    unsigned o = (unsigned) off & 0xfff;
    return 0xa001 | (((o >> 11) & 1) << 12) | (((o >> 4) & 1) << 11) | (((o >> 8) & 3) << 9) |
           (((o >> 10) & 1) << 8) | (((o >> 6) & 1) << 7) | (((o >> 7) & 1) << 6) |
           (((o >> 1) & 7) << 3) | (((o >> 5) & 1) << 2);
}

static uint32_t jal(unsigned rd, int off)
{
    unsigned o = (unsigned) off & 0x1fffff;
    return 0x6f | (rd << 7) | (((o >> 12) & 0xff) << 12) | (((o >> 11) & 1) << 20) |
           (((o >> 1) & 0x3ff) << 21) | (((o >> 20) & 1) << 31);
}

static uint32_t addi(unsigned rd, unsigned rs, int imm)
{
    return 0x13 | (rd << 7) | (rs << 15) | (((unsigned) imm & 0xfff) << 20);
}

static const unsigned distance[3] = {128, 324, 520};
static const unsigned result[3] = {0x15, 0x0a, 0x1b};

struct site {
    word page;
    unsigned off, width;
};

static const struct site sites[8] = {
    {PUBA, 30, 2},
    {PUBA, 4094, 2},
    {PUBA, 32, 4},
    {PUBA, 4092, 4},
    {PUBB, 30, 2},
    {PUBB, 4094, 2},
    {PUBB, 32, 4},
    {PUBB, 4092, 4},
};

static int direction(const struct site *s)
{
    return s->off > 2048 ? -1 : 1;
}

/* k = 0, 1, 2 select the old, new and third image of the parcel under test. */
static void put_parcel(word at, unsigned width, unsigned k, int sign)
{
    int off = sign * (int) distance[k];
    if (width == 2)
        PUT16(at, c_j(off));
    else
        PUT32(at, jal(5 + k, off));
}

static void put_entry(word at, unsigned width)
{
    if (width == 2)
        PUT16(at, 0x0001);
    else
        PUT32(at, 0x00000013);
}

static void build_code(const struct site *s)
{
    for (unsigned i = 0; i < 512; ++i)
        DATA(s->page)[i] = 0;
    put_entry(s->page + s->off - s->width, s->width);
    for (unsigned k = 0; k < 3; ++k) {
        word pad = s->page + s->off + direction(s) * (int) distance[k];
        if (s->width == 2) {
            PUT16(pad, c_li(28 + k, result[k]));
            PUT16(pad + 2, c_jr(1));
        } else {
            PUT32(pad, addi(28 + k, 0, result[k]));
            PUT32(pad + 4, 0x00008067);
        }
    }
    put_parcel(s->page + s->off, s->width, 0, direction(s));
}

static void dma_copy(word src, word dst)
{
    dma_engine_setup(src, dst, 64, 0, 0, 0, 0);
    dma_engine_start();
    word status = 0;
    for (unsigned i = 0; i < 16384; i++) {
        status = dma_engine_status();
        if (!(status & DMA_ENGINE_STATUS_BUSY))
            break;
    }
    __asm__ volatile("fence i,rw" ::: "memory");
    require(status == 2 && dma_engine_read(DMA_ENGINE_LINES) == 2);
    dma_engine_ack();
    require(!dma_engine_status());
}

static void pattern(word at, unsigned j)
{
    for (unsigned i = 0; i < 64; ++i)
        *(volatile uint8_t *) (at + i) = 1 + ((37 * i + 53 * j) % 127);
}

static void copy_out(volatile word *to, word from, unsigned n)
{
    for (unsigned i = 0; i < n; ++i)
        to[i] = *DATA(from + 8 * i);
}

static void setup(word menv, word senv)
{
    csr_write(0x30a, menv);
    activate(ROOT, 1, senv);
    require(csr_read(0x30a) == menv);
}

static __attribute__((unused)) void publication(unsigned p)
{
    const struct site *s = &sites[p];
    const int sign = direction(s);
    const word block = s->page + (s->off & ~63ul), slot = STAGE + 64 * p;
    begin(400, p, 592);
    build_code(s);
    for (unsigned i = 0; i < 8; ++i)
        DATA(slot)[i] = 0;
    put_entry(slot + (s->off & 63) - s->width, s->width);
    put_parcel(slot + (s->off & 63), s->width, 2, sign);
    pt[W_EXEC] = LEAF(s->page) | RX;
    pt[W_WRITE] = LEAF(s->page) | RW;
    pt[W_DMA] = LEAF(DMAPG) | RW;
    param[0] = VA(W_EXEC) + s->off - s->width;
    param[1] = VA(W_WRITE) + s->off;
    param[2] = s->width == 2 ? c_j(sign * (int) distance[1]) : jal(6, sign * (int) distance[1]);
    param[3] = VA(W_DMA);
    param[4] = slot;
    param[5] = block;
    setup(MENV, MENV);
    enter(OUT, 0, 0, POISON, U(s->width == 2 ? op_pubh : op_pubw), 0);
    volatile word *q = payload + 20;
    copy_out(q, RESULT, 19);
    copy_out(q + 20, block, 8);
    copy_out(q + 28, s->off < 2048 ? block + 64 : block - 64, 8);
    copy_out(q + 36, slot, 8);
    finish();
}

static __attribute__((unused)) void split(unsigned p)
{
    begin(401, p, 592);
    for (unsigned i = 0; i < 512; ++i)
        DATA(XPAGE1)[i] = DATA(XPAGE2)[i] = 0;
    PUT16(XPAGE1 + 4092, 0x0001);
    PUT16(XPAGE2 + 2, c_jr(1));
    pt[W_X1] = LEAF(XPAGE1) | RX;
    pt[W_X1W] = LEAF(XPAGE1) | RW;
    pt[W_X2W] = LEAF(XPAGE2) | RW;
    pt[W_X2] = LEAF(XPAGE2) | (p ? RX : RW);
    uint32_t word32 = addi(28, 0, 0x44);
    param[0] = VA(W_X1) + 4092;
    param[1] = VA(W_X1W) + 4094;
    param[2] = VA(W_X2W);
    param[3] = word32 & 0xffff;
    param[4] = word32 >> 16;
    setup(MENV, MENV);
    enter(OUT, 0, 0, POISON, U(op_split), 0);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    copy_out(q + 1, XPAGE1 + 4064, 4);
    copy_out(q + 5, XPAGE2, 4);
    finish();
}

static __attribute__((unused)) void ownership(unsigned group,
                                              unsigned p,
                                              unsigned blk,
                                              unsigned op,
                                              unsigned offset,
                                              unsigned supervisor,
                                              word menv,
                                              word senv)
{
    const word base = BLKPG + (blk ? 0xfc0 : 0x400);
    begin(group, p, 592);
    pattern(base, blk);
    pattern(base - 64, 2 + blk);
    pattern(base + 64, 4 + blk);
    for (int i = -1; i <= 1; ++i)
        CBO_FLUSH(base + 64 * i);
    pt[W_BLK] = LEAF(BLKPG) | RW;
    pt[W_BLKNC] = LEAF(BLKPG) | RW | (1ul << 61);
    pt[W_DMA] = LEAF(DMAPG) | RW;
    setup(menv | PBMTE, senv);
    word va = VA(W_BLK) + (base - BLKPG);
    if (supervisor)
        csr_set(mstatus, 1ul << 18);
    enter(OUT,
          va,
          va + offset,
          VA(W_BLKNC) + (base - BLKPG),
          supervisor ? (word) cbo_ops[op] : U(cbo_ops[op]),
          supervisor);
    csr_clear(mstatus, 1ul << 18);
    volatile word *q = payload + 20;
    copy_out(q, RESULT, 18);
    copy_out(q + 18, base, 8);
    dma_copy(base, VIEW);
    copy_out(q + 26, VIEW, 8);
    copy_out(q + 34, base - 64, 8);
    copy_out(q + 42, base + 64, 8);
    q[50] = csr_read(0x30a);
    q[51] = csr_read(0x10a);
    finish();
}

static const __attribute__((unused)) unsigned attribute[8] = {0, 1, 2, 0, 0, 2, 1, 0};

/* One phase of the attribute cycle. The entry maps region_pa; the probe uses the data page at va.
 */
static __attribute__((unused)) void attributes(unsigned group,
                                               unsigned p,
                                               word data_pa,
                                               word region_pa,
                                               word va,
                                               volatile word *entry,
                                               unsigned a,
                                               unsigned initial)
{
    const word pattern_base = SEED + 0x1000000ul * ((p & 7) + 1);
    begin(group, p, 592);
    if (initial) {
        for (unsigned i = 0; i < 8; ++i)
            DATA(data_pa)[i] = SEED + i;
        CBO_FLUSH(data_pa);
        CBO_FLUSH(data_pa + 32);
    }
    *entry = LEAF(region_pa) | RW | ((word) a << 61);
    param[0] = pattern_base;
    setup(MENV | PBMTE, MENV);
    enter(OUT, va, 0, POISON, U(a ? op_attr : op_attr_flush), 0);
    volatile word *q = payload + 20;
    copy_out(q, RESULT, 16);
    copy_out(q + 16, data_pa, 8);
    CBO_FLUSH(data_pa);
    CBO_FLUSH(data_pa + 32);
    q[24] = csr_read(0x30a);
    q[25] = *entry;
    finish();
}

static __attribute__((unused)) void fault(unsigned p)
{
    begin(404, p, 592);
    for (unsigned i = 0; i < 8; ++i)
        DATA(ATTRPG)[i] = SEED + i;
    CBO_FLUSH(ATTRPG);
    CBO_FLUSH(ATTRPG + 32);
    const unsigned pbmt[4] = {1, 3, 1, 2};
    pt[W_ATTR] = LEAF(ATTRPG) | RW | ((word) pbmt[p] << 61);
    setup(MENV | (p ? PBMTE : 0), MENV);
    enter(OUT, VA(W_ATTR), 0, POISON, U(p == 2 ? op_amo : p == 3 ? op_lr : op_ncload), 0);
    volatile word *q = payload + 20;
    q[0] = s_frame.x[5];
    q[1] = csr_read(0x30a);
    q[2] = pt[W_ATTR];
    copy_out(q + 3, ATTRPG, 8);
    finish();
}

static __attribute__((unused)) void hints(void)
{
    const word base = BLKPG + 0x400;
    begin(406, 0, 592);
    pattern(base, 0);
    pattern(base - 64, 2);
    pattern(base + 64, 4);
    for (int i = -1; i <= 1; ++i)
        CBO_FLUSH(base + 64 * i);
    pt[W_BLK] = LEAF(BLKPG) | RW;
    pt[15] = 0;
    param[0] = VA(15);
    setup(MENV, MENV);
    enter(OUT, VA(W_BLK) + 0x400, 0, POISON, U(op_hints), 0);
    volatile word *q = payload + 20;
    copy_out(q, RESULT, 8);
    copy_out(q + 8, base, 8);
    copy_out(q + 16, base - 64, 8);
    copy_out(q + 24, base + 64, 8);
    finish();
}

static __attribute__((unused)) void doorbell(unsigned p)
{
    const word menv = MENV | (p == 2), senv = MENV | (p == 0);
    begin(405, p, 592);
    for (unsigned i = 0; i < 8; ++i)
        DATA(DOORP)[i] = POISON;
    DATA(DOORF)[0] = 0;
    CBO_FLUSH(DOORP);
    CBO_FLUSH(DOORP + 32);
    CBO_FLUSH(DOORF);
    pt[W_DOORP] = LEAF(DOORP) | RW;
    pt[W_DOORF] = LEAF(DOORF) | RW;
    setup(menv, senv);
    enter(OUT, VA(W_DOORP), VA(W_DOORF), POISON, U(op_door), 0);
    volatile word *q = payload + 20;
    q[0] = csr_read(0x30a);
    q[1] = csr_read(0x10a);
    copy_out(q + 2, DOORP, 8);
    q[10] = *DATA(DOORF);
    dma_copy(DOORP, VIEW);
    dma_copy(DOORF, VIEW + 64);
    copy_out(q + 11, VIEW, 9);
    q[20] = *DATA(RESULT);
    q[21] = *DATA(RESULT + 8);
    finish();
}

#if RVA23_SLICE == 1
/* Management operations at four offsets in the block, from U and from S, and the denied grants. */
static const unsigned offsets[4] = {0, 31, 32, 63};

static void denied(unsigned p)
{
    static const word env[3] = {0x70, 0xb0, 0xc0}; /* CBZE, CBCFE and CBIE clear */
    static const unsigned op[3] = {3, 0, 2};       /* zero, clean, inval */
    /* Three groups of three: U mode with senvcfg clear, S mode with menvcfg clear, and U mode with
     * menvcfg clear while senvcfg still grants. */
    const unsigned k = p % 3, group = p / 3, supervisor = group == 1, machine = group != 0;
    ownership(411, p, 0, op[k], 0, supervisor, machine ? env[k] : MENV, machine ? MENV : env[k]);
}
#elif RVA23_SLICE == 2
/* The attribute cycle on a 2 MiB leaf one level down and on a 1 GiB leaf at the root. */
static void large(unsigned p)
{
    volatile word *mid = DATA(ROOT + 4096), *root = DATA(ROOT);
    if (p < 8)
        attributes(
            420, p, BIG2M + 0x3000, BIG2M, 0x40200000ul + 0x3000, &mid[1], attribute[p], p == 0);
    else
        attributes(420,
                   p,
                   BIGDATA,
                   0x80000000ul,
                   0xc0000000ul + (BIGDATA - 0x80000000ul),
                   &root[3],
                   attribute[p & 7],
                   p == 8);
}
#elif RVA23_SLICE == 3
/* DMA start from S and from U under the fences and FIOM settings listed in the checker. */
static void dma_start(unsigned group, unsigned p, unsigned supervisor)
{
    static char *const op[4] = {op_dma_ow, op_dma_ww, op_dma_ww, op_dma_full};
    const word base = BLKPG + 0x400, menv = MENV | (p == 1), senv = MENV | (p == 2);
    begin(group, p, 592);
    pattern(base, 0);
    pattern(base - 64, 2);
    pattern(base + 64, 4);
    for (int i = -1; i <= 1; ++i)
        CBO_FLUSH(base + 64 * i);
    pt[W_BLK] = LEAF(BLKPG) | RW;
    pt[W_DMA] = LEAF(DMAPG) | RW;
    param[0] = VA(W_DMA);
    param[1] = base;
    param[2] = VIEW;
    setup(menv, senv);
    if (supervisor)
        csr_set(mstatus, 1ul << 18);
    enter(OUT,
          VA(W_BLK) + (base - BLKPG),
          0,
          POISON,
          supervisor ? (word) op[p] : U(op[p]),
          supervisor);
    csr_clear(mstatus, 1ul << 18);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    copy_out(q + 1, VIEW, 8);
    copy_out(q + 9, base, 8);
    copy_out(q + 17, base - 64, 8);
    copy_out(q + 25, base + 64, 8);
    q[33] = csr_read(0x30a);
    q[34] = csr_read(0x10a);
    finish();
}
#endif

int main(void)
{
    init(RVA23_SUCCESSOR, DELEG | 0x10a0);
    pt = tables(ROOT, PRIVPG, RESULT);
#if RVA23_SLICE == 0
    for (unsigned p = 0; p < 8; ++p)
        publication(p);
    for (unsigned p = 0; p < 2; ++p)
        split(p);
    for (unsigned p = 0; p < 8; ++p)
        ownership(402, p, p >> 2, p & 3, 0, 0, MENV, MENV);
    for (unsigned p = 0; p < 8; ++p)
        attributes(403, p, ATTRPG, ATTRPG, VA(W_ATTR), &pt[W_ATTR], attribute[p], p == 0);
    for (unsigned p = 0; p < 4; ++p)
        fault(p);
    for (unsigned p = 0; p < 3; ++p)
        doorbell(p);
    hints();
#elif RVA23_SLICE == 1
    for (unsigned p = 0; p < 32; ++p)
        ownership(410, p, (p >> 3) & 1, p & 3, offsets[(p >> 2) & 3], p >> 4, MENV, MENV);
    for (unsigned p = 0; p < 9; ++p)
        denied(p);
#elif RVA23_SLICE == 2
    for (unsigned p = 0; p < 16; ++p)
        large(p);
#else
    for (unsigned p = 0; p < 4; ++p)
        dma_start(430, p, 1);
    for (unsigned p = 0; p < 4; ++p)
        dma_start(431, p, 0);
#endif
    publish();
}
