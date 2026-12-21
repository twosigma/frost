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

/* Q5: a coherent engine hands work to the hart through a flag, a repaired translated LR restarts,
 * and the engine, a timer compare and an HPM overflow meet at one interrupt boundary. Every case
 * is one ordered trial; the checker owns the expected words. */
#include "layout.h"

#define CASE 64
#define BYTES (16 + 8 * (20 + CASE))
#define Q (payload + 20)
#define DMAREG(o) ((volatile uint32_t *) (VA(W_DMA) + (o)))
#define MODE_STATUS (DMA_ENGINE_MODE_FILL | DMA_ENGINE_MODE_STATUS)
#define MODE_BURST (MODE_STATUS | DMA_ENGINE_MODE_BURST)
#define MODE_IRQ (MODE_STATUS | DMA_ENGINE_MODE_IRQ)

static volatile word *pt;


static void windows(void)
{
    pt[W_FA] = LEAF(FLGO) | SO;
    pt[W_FB] = LEAF(FLGO) | SO;
    pt[W_PAY] = LEAF(PAY) | SO;
    pt[W_LR] = 0;
    pt[W_DMA] = LEAF(DMAPG) | SO;
    pt[W_APL] = LEAF(APLPG) | SO;
}

static void clear_case(void)
{
    for (unsigned i = 0; i < 96; ++i)
        DATA(RESULT)[i] = POISON;
}

static void fill_page(word pa, word value)
{
    for (unsigned i = 0; i < 512; ++i)
        DATA(pa)[i] = value;
}

/* Service the interrupts of a rendezvous trial and repair the faulting LR. Return nonzero to
 * resume the interrupted instruction. Every entry counts, including the last one. */
word on_s(word time)
{
    (void) time;
    const word taken = entries++;
    if (!taken)
        remember(&s_frame);
    const word cause = s_frame.cause;
    if (id == 501 || id == 520 || id == 521) {
        if (!taken) {
            require(cause == 13);
            pt[W_LR] = LEAF(LRN) | SO;
            if (id == 521)
                __asm__ volatile("fence rw,rw\nsfence.vma %0, %1" ::"r"(VA(W_LR) + LRPOS), "r"(1ul)
                                 : "memory");
            else
                __asm__ volatile("fence rw,rw\nsfence.vma" ::: "memory");
            if (id == 520) {
                csr_write(0x14d, 0ul);
                for (unsigned n = 0; n < 100000 && !(csr_read(sip) & 32); ++n) {
                }
                /* Resume with SIE set, so the pending timer interrupt is taken at the restarted LR.
                 */
                s_frame.status |= 0x20;
            }
            return 1;
        }
        if (id == 520 && cause == IRQ_STI) {
            require(taken == 1);
            csr_write(0x14d, ~0ul);
            for (unsigned n = 0; n < 100000 && (csr_read(sip) & 32); ++n) {
            }
            return 1;
        }
        return 0;
    }
    if (id != 502 && id != 503 && id != 530 && id != 531)
        return 0;
    if (!(cause >> 63))
        return 0;
    require(taken < 3);
    volatile word *q = Q + 16 + 12 * taken;
    q[0] = cause;
    q[1] = s_frame.pc;
    q[2] = s_frame.tval;
    q[3] = s_frame.status & 0x122;
    q[4] = csr_read(sip);
    q[5] = csr_read(0xda0);
    if (cause == IRQ_SEI) {
        if (id == 531) {
            q[6] = *(volatile uint32_t *) (VA(W_APL) + 0x1c);
        } else {
            q[6] = csr_swap(0x15c, 0ul);
        }
        __asm__ volatile("fence i,r" ::: "memory");
        q[7] = *DMAREG(DMA_ENGINE_CTRL);
        q[8] = *(volatile uint32_t *) (FLGN + FLAG);
        q[9] = *(volatile uint32_t *) (PAY + FILL);
        *DMAREG(DMA_ENGINE_ACK) = 1;
        __asm__ volatile("fence rw,rw" ::: "memory");
        for (unsigned n = 0; n < 100000 && (csr_read(sip) & 512); ++n) {
        }
        q[10] = csr_read(sip);
        q[11] = csr_read(0x15c);
    } else if (cause == IRQ_STI) {
        csr_write(0x14d, ~0ul);
        for (unsigned n = 0; n < 100000 && (csr_read(sip) & 32); ++n) {
        }
        q[10] = csr_read(sip);
        q[11] = csr_read(0x14d);
    } else if (cause == IRQ_LCOFI) {
        csr_clear(sip, 1ul << 13);
        q[10] = csr_read(sip);
        q[11] = csr_read(0xda0);
    }
    return 1;
}

/* Q5a. A DMA fill with a trailing status word completes into a flag that the hart polls through
 * an alias retargeted from a poisoned page; the payload is read with ordinary loads. */
static void handoff(unsigned group, unsigned ph, unsigned lane, unsigned mode, int relaxed)
{
    begin(group, ph, BYTES);
    clear_case();
    DATA(FLGO)[FLAG / 8] = OLD_FLAG;
    DATA(FLGO)[NEIGHBOR / 8] = POISON;
    DATA(FLGN)[FLAG / 8] = lane ? 0x00000000cafebeeful : 0xfeedface00000000ul;
    DATA(FLGN)[NEIGHBOR / 8] = 0x1111111111111111ul;
    fill_page(PAY, POISON);
    windows();
    activate(ROOT, 1, 0xf0);
    volatile word *p = DATA(PARAMS);
    p[0] = VA(W_FA) + FLAG + lane;
    p[1] = VA(W_FB) + FLAG + lane;
    p[2] = (word) &pt[W_FA];
    p[3] = LEAF(FLGN) | SO;
    p[4] = VA(W_PAY) + FILL;
    p[5] = VA(W_DMA);
    p[6] = VA(W_FA) + NEIGHBOR;
    p[7] = mode;
    p[8] = FLGN + FLAG + lane;
    p[9] = FLGN + FLAG;
    p[10] = FLGO + FLAG;
    p[11] = PAY + FILL;
    p[12] = 20000;
    p[13] = 0xd1d1d1d1d1d1d1d1ul;
    csr_set(mstatus, 1ul << 18);
    enter(OUT, 0, 0, POISON, (word) (relaxed ? op_handoff_rx : op_handoff), 1);
    copy_words(Q, DATA(RESULT), 29);
    Q[29] = DATA(FLGN)[FLAG / 8];
    Q[30] = DATA(FLGO)[FLAG / 8];
    Q[31] = DATA(FLGN)[NEIGHBOR / 8];
    Q[32] = DATA(PAY)[(FILL - 8) / 8];
    Q[33] = DATA(PAY)[FILL / 8];
    Q[34] = DATA(PAY)[(FILL + 64) / 8];
    Q[35] = DATA(RESULT)[35];
    finish();
}

/* Q5b. The first LR faults on an invalid leaf; the handler maps a different page and the same
 * LR restarts. W and D reservations, then the SC that must succeed. */
static void lrsc(unsigned group, unsigned ph, unsigned dword)
{
    begin(group, ph, BYTES);
    clear_case();
    fill_page(LRO, 0x7777777777777777ul);
    fill_page(LRN, POISON);
    fill_page(LRX, POISON);
    DATA(LRN)[LRPOS / 8] = dword ? 0x8000000000000007ul : 0x5a5a5a5a80000007ul;
    windows();
    csr_write(mie, group == 520 ? 32ul : 0ul);
    activate(ROOT, 1, 0xf0);
    DATA(PARAMS)[0] = VA(W_LR) + LRPOS;
    csr_set(mstatus, 1ul << 18);
    enter(OUT, 0, 0, POISON, (word) (dword ? op_lrsc_d : op_lrsc_w), 1);
    csr_write(mie, 0);
    copy_words(Q, DATA(RESULT), 3);
    Q[3] = DATA(LRN)[LRPOS / 8];
    Q[4] = DATA(LRO)[LRPOS / 8];
    Q[5] = DATA(LRX)[LRPOS / 8];
    Q[6] = pt[W_LR];
    finish();
}

static void quiesce(void)
{
    csr_write(mie, 0);
    csr_write(mideleg, 32);
    csr_write(0x14d, ~0ul);
    csr_write(0x323, 0ul);
    csr_write(0xb03, 0ul);
    APLIC_CLRIENUM(APLIC_S_BASE) = 3;
    imsic_write(1, IMSIC_EIE0, 0);
    imsic_write(1, IMSIC_EIDELIVERY, 0);
    imsic_write(1, IMSIC_EIP0, 0);
    APLIC_DOMAINCFG(APLIC_S_BASE) = 0;
    APLIC_DOMAINCFG(APLIC_M_BASE) = 0;
}

/* Q5c. mode 0: direct stvec and a supervisor continuation; mode 1: vectored stvec and a user
 * continuation. delay 1 holds IMSIC delivery back, 2 holds the timer back. Group 531 uses the
 * supervisor APLIC in direct delivery with an empty IMSIC. */
static void rendezvous(unsigned group, unsigned ph, unsigned user, unsigned delay)
{
    const int direct = group == 531;
    begin(group, ph, BYTES);
    clear_case();
    fill_page(PAY, POISON);
    DATA(FLGN)[FLAG / 8] = 0xfeedface00000000ul;
    DATA(FLGO)[FLAG / 8] = 0;
    windows();
    csr_write(mideleg, 0x2220ul);
    csr_write(mie, 0x2220ul);
    csr_write(mcounteren, 10ul);
    csr_set(0x30c, 0x1c00000000000000ul);
    csr_write(0x320, 0ul);
    APLIC_SOURCECFG(APLIC_M_BASE, 3) = APLIC_SOURCE_DELEGATE;
    APLIC_SOURCECFG(APLIC_S_BASE, 3) = APLIC_SOURCE_LEVEL_HIGH;
    if (direct) {
        APLIC_DOMAINCFG(APLIC_M_BASE) = APLIC_DOMAINCFG_IE;
        APLIC_TARGET(APLIC_S_BASE, 3) = 1;
        APLIC_SETIENUM(APLIC_S_BASE) = 3;
        APLIC_IDELIVERY(APLIC_S_BASE) = 1;
        APLIC_ITHRESHOLD(APLIC_S_BASE) = 0;
        APLIC_DOMAINCFG(APLIC_S_BASE) = APLIC_DOMAINCFG_IE;
    } else {
        /* The target register holds an EIID only once the domain is in MSI mode. */
        APLIC_DOMAINCFG(APLIC_M_BASE) = APLIC_DOMAINCFG_IE | APLIC_DOMAINCFG_DM;
        APLIC_DOMAINCFG(APLIC_S_BASE) = APLIC_DOMAINCFG_IE | APLIC_DOMAINCFG_DM;
        APLIC_TARGET(APLIC_S_BASE, 3) = 24;
        APLIC_SETIENUM(APLIC_S_BASE) = 3;
    }
    imsic_write(1, IMSIC_EITHRESHOLD, 0);
    imsic_write(1, IMSIC_EIE0, direct ? 0ul : (1ul << 24));
    imsic_write(1, IMSIC_EIDELIVERY, direct ? IMSIC_APLIC_DELIVERY : (delay == 1 ? 0ul : 1ul));
    csr_write(0x323, (1ul << 62) | (1ul << 60) | 3);
    csr_write(0xb03, (word) -6l);
    activate(ROOT, 1, 0xf0);
    volatile word *p = DATA(PARAMS);
    p[0] = VA(W_DMA);
    p[1] = user ? (word) vtab | 1 : (word) s_vector;
    p[2] = user ? U(cont_u) : (word) cont_s;
    p[3] = user ? 0x20 : 0x120;
    p[4] = direct ? MODE_IRQ : MODE_IRQ;
    p[5] = FLGN + FLAG;
    p[6] = PAY + FILL;
    p[7] = delay;
    p[8] = 20000;
    p[9] = direct ? IMSIC_APLIC_DELIVERY : 1;
    csr_set(mstatus, 1ul << 18);
    enter(OUT, 0, 0, POISON, (word) op_round, 1);
    quiesce();
    copy_words(Q, DATA(RESULT), 6);
    Q[6] = DATA(FLGN)[FLAG / 8];
    Q[7] = DATA(PAY)[FILL / 8];
    Q[8] = DATA(PAY)[(FILL + 56) / 8];
    Q[9] = *(volatile uint32_t *) (DMAPG + DMA_ENGINE_CTRL);
    finish();
}

int main(void)
{
    init(RVA23_SUCCESSOR, DELEG);
    pt = tables(ROOT, PRIVPG, RESULT);
#if RVA23_SLICE == 0
    handoff(500, 0, 0, MODE_STATUS, 0);
    handoff(500, 1, 4, MODE_STATUS, 0);
    lrsc(501, 0, 0);
    lrsc(501, 1, 1);
    rendezvous(502, 0, 0, 0);
    rendezvous(502, 1, 0, 0);
    rendezvous(503, 0, 1, 0);
    rendezvous(503, 1, 1, 0);
#elif RVA23_SLICE == 1
    handoff(510, 0, 0, MODE_BURST, 0);
    handoff(510, 1, 4, MODE_BURST, 0);
    handoff(510, 2, 0, MODE_STATUS, 1);
    handoff(510, 3, 4, MODE_STATUS, 1);
#elif RVA23_SLICE == 2
    lrsc(520, 0, 0);
    lrsc(520, 1, 1);
    lrsc(521, 0, 0);
    lrsc(521, 1, 1);
#else
    rendezvous(530, 0, 0, 1);
    rendezvous(530, 1, 0, 2);
    rendezvous(530, 2, 1, 1);
    rendezvous(531, 0, 0, 0);
#endif
    publish();
}
