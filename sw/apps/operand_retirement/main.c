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

/* Sscounterenw and Sscofpmf with the instructions that retire while the counters run,
 * matched-timing twins for Zkt and Zvkt, and the supervisor interrupt file revoked while an
 * identity is pending.
 *
 * Cases 700 and 701 enter an isolated S or U body by MRET from machine mode, so nothing but the
 * body retires below M while counters 3 (retired branches) and 10 (retired instructions) are
 * released with MINH set. Machine mode then freezes every counter and snapshots the counters, event
 * words, overflow shadow, pending bit and the return trap. Case 720 checks which counter-enable
 * bits are writable from M and from S. Case 710 runs the counter reads through the shared harness
 * from U and S mode with both overflow indications live. Case 730 runs five dependent pairs, one
 * record each (XOR then ADD, MUL then XOR, vector add then vector xor, mask xor then mask or,
 * vector element move then ADD), as twelve windows; the checker compares the retirement cycles of
 * windows that carry different operands. Case 740 revokes the interrupt-file state enable while an
 * identity and an overflow request are pending. The checker derives every expected word.
 */
#include "aplic.h"
#include "imsic.h"
#include "layout.h"

/* One launch: the writes machine mode makes, then the body. A zero event value or a zero seed flag
 * leaves that part alone. A zero body skips the launch and only snapshots. */
struct round {
    word ev3, ev10; /* mhpmevent3 and mhpmevent10, written when non-zero */
    word c3, c10;   /* counter seeds, written when seed is set */
    unsigned seed, clr;
    word men, sen, inh;
    char *body;
};

static word saved_stvec;

static void prologue(unsigned service)
{
    csr_write(satp, 0);
    sync_pages();
    delegate(0);
    csr_write(mideleg, 32 | LCOFIP);
    saved_stvec = csr_read(stvec);
    if (service) {
        csr_write(stvec, (word) q7_svc_vec);
        csr_write(mie, LCOFIP);
        csr_clear(mstatus, 2);
    }
}

static void epilogue(void)
{
    csr_write(mie, 0);
    csr_write(mideleg, 32);
    csr_write(stvec, saved_stvec);
    csr_clear(mstatus, 0x22);
    delegate(DELEG | 0x10a0);
    trial_end(token);
}

static void run_round(volatile word *snap, const struct round *r, word mpp)
{
    csr_write(0x320, FROZEN);
    if (r->ev3)
        csr_write(0x323, r->ev3);
    if (r->ev10)
        csr_write(0x32a, r->ev10);
    if (r->seed) {
        csr_write(0xb03, r->c3);
        csr_write(0xb0a, r->c10);
    }
    csr_write(0x306, r->men);
    csr_write(0x106, r->sen);
    if (r->clr)
        csr_clear(mip, LCOFIP);
    for (unsigned i = 0; i < 10; ++i)
        q7_area[i] = 0;
    csr_clear(mstatus, 2); /* SIE stays clear until a body enables it */
    csr_write(0x320, r->inh);
    if (r->body)
        q7_launch((word) r->body, mpp);
    csr_write(0x320, FROZEN);
    snap[0] = csr_read(0x320);
    snap[1] = csr_read(0xb03);
    snap[2] = csr_read(0xb0a);
    snap[3] = csr_read(0x323);
    snap[4] = csr_read(0x32a);
    snap[5] = csr_read(0xda0);
    snap[6] = csr_read(mip) & LCOFIP;
    snap[7] = q7_area[6];
    snap[8] = q7_area[7];
    snap[9] = q7_area[8];
    for (unsigned i = 0; i < 6; ++i)
        snap[10 + i] = q7_area[i];
}

/* Case 700. Phase 0 runs the bodies in S, phase 1 in U. Round 0 wraps both counters, rounds 1 to 3
 * read scountovf under three machine masks, round 4 clears LCOFIP through sip, round 5 wraps with
 * both OF bits still set, round 6 clears one OF and wraps again, rounds 7 and 8 wrap one counter
 * at a time, round 9 wraps both and round 10 clears both OF bits while the pending bit is set,
 * round 11 filters counter 3 in the mode of the body, and round 12 inhibits the selected and seeded
 * counter 3 with mcountinhibit while counter 10 wraps. */
static const struct round wrap_rounds[13] = {
    {MINH | 3, MINH | 10, -3ul, -7ul, 1, 1, 0x7ff, 0x7ff, RUN, q7_body_wrap},
    {0, 0, 0, 0, 0, 0, 0x7ff, 0x7ff, FROZEN, q7_body_ovf},
    {0, 0, 0, 0, 0, 0, 0x008, 0x7ff, FROZEN, q7_body_ovf},
    {0, 0, 0, 0, 0, 0, 0x400, 0x7ff, FROZEN, q7_body_ovf},
    {0, 0, 0, 0, 0, 0, 0x7ff, 0x7ff, FROZEN, q7_body_clr},
    {0, 0, -3ul, -7ul, 1, 1, 0x7ff, 0x7ff, RUN, q7_body_wrap},
    {MINH | 3, 0, -3ul, -7ul, 1, 0, 0x7ff, 0x7ff, RUN, q7_body_wrap},
    {MINH | 3, MINH | 10, -3ul, -1000ul, 1, 1, 0x7ff, 0x7ff, RUN, q7_body_wrap},
    {MINH | 3, MINH | 10, -1000ul, -7ul, 1, 1, 0x7ff, 0x7ff, RUN, q7_body_wrap},
    {MINH | 3, MINH | 10, -3ul, -7ul, 1, 1, 0x7ff, 0x7ff, RUN, q7_body_wrap},
    {MINH | 3, MINH | 10, 0, 0, 0, 0, 0x7ff, 0x7ff, FROZEN, 0},
    {0, MINH | 10, -3ul, -7ul, 1, 1, 0x7ff, 0x7ff, RUN, q7_body_wrap},
    {MINH | 3, MINH | 10, -3ul, -7ul, 1, 1, 0x7ff, 0x7ff, RUN10, q7_body_wrap},
};

static void wrap(unsigned user)
{
    begin(700, user, 16 + 8 * SNAP_WORDS * 13);
    prologue(0);
    for (unsigned i = 0; i < 13; ++i) {
        struct round r = wrap_rounds[i];
        if (i == 11)
            r.ev3 = MINH | (user ? UINH : SINH) | 3;
        run_round(payload + SNAP_WORDS * i, &r, user ? 0 : 1);
    }
    epilogue();
}

/* Case 701. S enables SIE after the sled, takes the delegated overflow interrupt, clears LCOFIP
 * through sip and returns (round 0); a wrap with OF still set is silent (round 1); clearing OF
 * rearms the counter and the interrupt is taken again (round 2). */
static const struct round service_rounds[3] = {
    {0, MINH | 10, 0, -5ul, 1, 1, 0x7ff, 0x7ff, RUN10, q7_body_svc},
    {0, 0, 0, -5ul, 1, 1, 0x7ff, 0x7ff, RUN10, q7_body_svc},
    {0, MINH | 10, 0, -5ul, 1, 1, 0x7ff, 0x7ff, RUN10, q7_body_svc},
};

static void service(void)
{
    begin(701, 0, 16 + 8 * SNAP_WORDS * 3);
    prologue(1);
    for (unsigned i = 0; i < 3; ++i)
        run_round(payload + SNAP_WORDS * i, &service_rounds[i], 1);
    epilogue();
}

/* Case 720. Machine mode writes each enable bit of scounteren and mcounteren and reads it back,
 * then S writes scounteren from the launcher and U attempts the same write. */
static void enables(void)
{
    static const struct round none = {0, 0, 0, 0, 0, 0, 0x7ff, 0, FROZEN, q7_body_sen};
    begin(720, 0, 16 + 8 * (22 + SNAP_WORDS * 2));
    volatile word *q = payload;
    unsigned n = 0;
    for (unsigned k = 3; k <= 10; ++k) {
        csr_write(0x106, 1ul << k);
        q[n++] = csr_read(0x106);
        csr_write(0x306, 1ul << k);
        q[n++] = csr_read(0x306);
    }
    csr_write(0x106, ~0ul);
    q[n++] = csr_read(0x106);
    csr_write(0x306, ~0ul);
    q[n++] = csr_read(0x306);
    csr_write(0x106, ~0x7fful);
    q[n++] = csr_read(0x106);
    csr_write(0x306, ~0x7fful);
    q[n++] = csr_read(0x306);
    csr_write(0x106, 2);
    q[n++] = csr_read(0x106);
    csr_write(0x320, ~0ul);
    q[n++] = csr_read(0x320);
    csr_write(0x320, FROZEN);
    csr_write(0x306, 0x7ff);
    csr_write(0x106, 0x7ff);
    prologue(0);
    for (unsigned user = 0; user < 2; ++user)
        run_round(payload + n + SNAP_WORDS * user, &none, user ? 0 : 1);
    epilogue();
}

/* Case 710. One counter read from U or S under one pair of enable masks, with both overflow
 * indications live and the counters frozen at known values. */
#define SEED3 0x1234000000000003ul
#define SEED10 0x123400000000000aul

struct access {
    unsigned supervisor;
    char *op;
    word men, sen;
};

static const struct access accesses[15] = {
    {0, op_c3, 0x408, 0x408},
    {0, op_c10, 0x408, 0x008},
    {0, op_c10, 0x008, 0x408},
    {0, op_c10, 0x408, 0x408},
    {0, op_c3, 0x400, 0x7ff},
    {0, op_c11, 0x7ff, 0x7ff},
    {0, op_ovf, 0x7ff, 0x7ff},
    {1, op_c3, 0x008, 0x000},
    {1, op_c10, 0x008, 0x7ff},
    {1, op_c10, 0x400, 0x000},
    {1, op_c11, 0x7ff, 0x7ff},
    {1, op_ovf, 0x008, 0x000},
    {1, op_ovf, 0x400, 0x7ff},
    {1, op_ovf, 0x408, 0x408},
    {1, op_ovf, 0x000, 0x7ff},
};

static void access_trial(unsigned p)
{
    const struct access *a = &accesses[p];
    begin(710, p, 16 + 8 * 28);
    csr_write(0x320, FROZEN);
    csr_write(0x323, OF | MINH | 3);
    csr_write(0x32a, OF | MINH | 10);
    csr_write(0xb03, SEED3);
    csr_write(0xb0a, SEED10);
    csr_write(0x306, a->men);
    csr_write(0x106, a->sen);
    activate(ROOT, 1, MENV);
    if (a->supervisor)
        csr_set(mstatus, 1ul << 18); /* SUM: the probe stores its result through the user window */
    enter(OUT, 0, 0, POISON, a->supervisor ? (word) a->op : U(a->op), a->supervisor);
    csr_clear(mstatus, 1ul << 18);
    volatile word *q = payload + 20;
    q[0] = *DATA(RESULT);
    q[1] = csr_read(0x306);
    q[2] = csr_read(0x106);
    q[3] = csr_read(0xb03);
    q[4] = csr_read(0xb0a);
    q[5] = csr_read(0xda0);
    q[6] = csr_read(0x323);
    q[7] = csr_read(0x32a);
    finish();
}

/* Case 730, one record per chain. A window is one MRET into the same aligned body, which retires a
 * marker, the producer, the consumer and a trailing marker and then takes an ECALL. Per data pair
 * the windows run two warm-ups with operand set A, then A, A, B and A, so that the checker has an
 * A/A calibration, an A/B match and a B/A match. Operands are the only thing that changes. */
#define ONES (~0ul)
#define WIN_WORDS 28
#define WINDOWS 12

#define SCALAR(a3, a4, a5) {a3, a4, a5}
#define VECTOR(a5, avl, vtype, l0, l1, l2, l3, m0, m1, m2, m3)                                     \
    {0, 0, a5, avl, vtype, 0, 0, 0, l0, l1, l2, l3, m0, m1, m2, m3}
#define JUNK1 0x0123456789abcdeful
#define JUNK2 0xfedcba9876543210ul
#define JUNK3 0xdeadbeefdeadbeeful

/* Chain, data pair, operand set (A then B). Pair 0 is zero against all ones, pair 1 is low against
 * high one-hot bits. Vector types are e64 m1 (0xd8), e8 m8 (0xc3) and e32 m1 (0xd0). */
static const word twin_ops[5][2][2][16] = {
    {{SCALAR(0, 0, 0), SCALAR(ONES, 0, ONES)},
     {SCALAR(1ul << 0, 1ul << 1, 1ul << 2), SCALAR(1ul << 63, 1ul << 62, 1ul << 61)}},
    {{SCALAR(0, 0, 0), SCALAR(ONES, ONES, ONES)},
     {SCALAR(1ul << 0, 1ul << 1, 1ul << 2), SCALAR(1ul << 63, 1ul << 0, 1ul << 61)}},
    {{VECTOR(0, 4, 0xd8, 0, 0, 0, 0, 0, 0, 0, 0),
      VECTOR(0, 4, 0xd8, ONES, ONES, ONES, ONES, ONES, ONES, ONES, ONES)},
     {VECTOR(0,
             4,
             0xd8,
             1ul << 0,
             1ul << 1,
             1ul << 2,
             1ul << 3,
             1ul << 4,
             1ul << 5,
             1ul << 6,
             1ul << 7),
      VECTOR(0,
             4,
             0xd8,
             1ul << 63,
             1ul << 62,
             1ul << 61,
             1ul << 60,
             1ul << 59,
             1ul << 58,
             1ul << 57,
             1ul << 56)}},
    {{VECTOR(0, 256, 0xc3, 0, 0, 0, 0, 0, 0, 0, 0),
      VECTOR(0, 256, 0xc3, ONES, ONES, ONES, ONES, 0, 0, 0, 0)},
     {VECTOR(0,
             256,
             0xc3,
             1ul << 0,
             1ul << 1,
             1ul << 2,
             1ul << 3,
             1ul << 4,
             1ul << 5,
             1ul << 6,
             1ul << 7),
      VECTOR(0,
             256,
             0xc3,
             1ul << 63,
             1ul << 62,
             1ul << 61,
             1ul << 60,
             1ul << 59,
             1ul << 58,
             1ul << 57,
             1ul << 56)}},
    {{VECTOR(0,
             8,
             0xd0,
             0xcafef00d00000000ul,
             JUNK1,
             JUNK2,
             JUNK3,
             JUNK3,
             JUNK2,
             JUNK1,
             0x5555555555555555ul),
      VECTOR(ONES,
             8,
             0xd0,
             0xcafef00dfffffffful,
             JUNK1,
             JUNK2,
             JUNK3,
             JUNK3,
             JUNK2,
             JUNK1,
             0x5555555555555555ul)},
     {VECTOR(4,
             8,
             0xd0,
             0xcafef00d00000001ul,
             JUNK1,
             JUNK2,
             JUNK3,
             JUNK3,
             JUNK2,
             JUNK1,
             0x5555555555555555ul),
      VECTOR(1ul << 61,
             8,
             0xd0,
             0xcafef00d80000000ul,
             JUNK1,
             JUNK2,
             JUNK3,
             JUNK3,
             JUNK2,
             JUNK1,
             0x5555555555555555ul)}},
};
static char *const twin_body[5] = {q7a_xa, q7a_mx, q7a_va, q7a_vm, q7a_vs};
static const unsigned char twin_order[6] = {0, 0, 0, 0, 1, 0};

/* One window: the operand block is replaced at the same address, the body is entered, and the words
 * of the return trap, a1 to a6 and (for a vector chain) v0 to v3, vl and vtype are recorded. */
static void window(volatile word *snap, unsigned chain, const word *ops)
{
    for (unsigned i = 0; i < 16; ++i)
        q7a_ops[i] = ops[i];
    for (unsigned i = 0; i < 10; ++i)
        q7_area[i] = 0;
    for (unsigned i = 0; i < WIN_WORDS; ++i)
        snap[i] = 0;
    q7a_launch((word) twin_body[chain], q7a_ops, chain >= 2);
    for (unsigned i = 0; i < 9; ++i)
        snap[i] = q7_area[i];
    if (chain >= 2) {
        q7a_collect(q7a_out);
        for (unsigned i = 0; i < 18; ++i)
            snap[9 + i] = q7a_out[i];
    }
}

static void timing(unsigned chain)
{
    begin(730, chain, 16 + 8 * WIN_WORDS * WINDOWS);
    prologue(0);
    csr_write(0x320, FROZEN);
    for (unsigned pair = 0; pair < 2; ++pair)
        for (unsigned k = 0; k < 6; ++k)
            window(
                payload + WIN_WORDS * (6 * pair + k), chain, twin_ops[chain][pair][twin_order[k]]);
    epilogue();
}

/* Case 740. The overflow request of case 700 and identity 24 of the supervisor interrupt file are
 * pending, delivery to S is masked at the hart (SIE clear, no interrupt enabled), and machine mode
 * clears only the IMSIC state-enable bit. The first claim by CSRRW from S must trap with the
 * instruction word in mtval and leave the file, the selector and the counters as they were. Machine
 * mode reads the state without claiming, restores the bit, and the same CSRRW retires once and
 * claims; a second read in the same body finds the file empty. Phase 0 raises the identity with a
 * message store, phase 1 through a software-pending source of the supervisor APLIC domain. */
#define EID 24
#define TOP24 (((word) EID << 16) | EID)
#define STATEEN_ALL 0xdc00000000000000ul
#define STATEEN_IMSIC (1ul << 58)
#define SEL_EIE0 0xc0ul
#define SEIP 0x200ul
#define REVOKE_WORDS 73

static word wait_top(word want)
{
    word top = 0;
    for (unsigned n = 0; n < 4000; ++n) {
        top = csr_read(0x15c);
        if (top == want)
            break;
    }
    return top;
}

/* Reads from M that never claim: the selector first, then the top identity, pending, enable,
 * threshold and delivery registers of the file, the state enable and the pending interrupts. */
static void file_words(volatile word *q)
{
    q[0] = csr_read(0x150);
    q[1] = csr_read(0x15c);
    q[2] = imsic_read(1, IMSIC_EIP0);
    q[3] = imsic_read(1, IMSIC_EIE0);
    q[4] = imsic_read(1, IMSIC_EITHRESHOLD);
    q[5] = imsic_read(1, IMSIC_EIDELIVERY);
    q[6] = csr_read(0x30c);
    q[7] = csr_read(mip) & (LCOFIP | SEIP);
    csr_write(0x150, SEL_EIE0);
}

static void overflow_words(volatile word *q)
{
    q[0] = csr_read(0xb03);
    q[1] = csr_read(0xb0a);
    q[2] = csr_read(0x323);
    q[3] = csr_read(0x32a);
    q[4] = csr_read(0xda0);
}

static void claim_launch(volatile word *q)
{
    for (unsigned i = 0; i < 10; ++i)
        q7_area[i] = 0;
    q7_launch((word) q7_body_topei, 1);
    for (unsigned i = 0; i < 9; ++i)
        q[i] = q7_area[i];
}

static void revoke(unsigned via_aplic)
{
    static const struct round overflow = {
        MINH | 3, MINH | 10, -3ul, -7ul, 1, 1, 0x7ff, 0x7ff, RUN, q7_body_wrap};
    begin(740, via_aplic, 16 + 8 * REVOKE_WORDS);
    volatile word *q = payload;
    prologue(0);
    csr_write(0x30c, STATEEN_ALL);
    imsic_write(1, IMSIC_EIDELIVERY, 1);
    imsic_write(1, IMSIC_EITHRESHOLD, 0);
    imsic_write(1, IMSIC_EIE0, 1ul << EID);
    imsic_write(1, IMSIC_EIP0, 0);
    run_round(q, &overflow, 1);
    if (via_aplic) {
        /* Both domains enter MSI mode before any target is written: the target register holds the
         * message identity only in that mode. */
        imsic_write(0, IMSIC_EIDELIVERY, 1);
        APLIC_DOMAINCFG(APLIC_M_BASE) = APLIC_DOMAINCFG_IE | APLIC_DOMAINCFG_DM;
        APLIC_DOMAINCFG(APLIC_S_BASE) = APLIC_DOMAINCFG_IE | APLIC_DOMAINCFG_DM;
        APLIC_SOURCECFG(APLIC_M_BASE, 2) = APLIC_SOURCE_DELEGATE;
        APLIC_SOURCECFG(APLIC_S_BASE, 2) = APLIC_SOURCE_DETACHED;
        APLIC_TARGET(APLIC_S_BASE, 2) = EID;
        APLIC_SETIENUM(APLIC_S_BASE) = 2;
        APLIC_SETIPNUM(APLIC_S_BASE) = 2;
    } else {
        imsic_send(1, 0, EID);
    }
    (void) wait_top(TOP24);
    csr_write(0x150, SEL_EIE0);
    file_words(q + 16);
    overflow_words(q + 24);
    csr_clear(0x30c, STATEEN_IMSIC);
    claim_launch(q + 29);
    file_words(q + 38);
    overflow_words(q + 46);
    csr_set(0x30c, STATEEN_IMSIC);
    claim_launch(q + 51);
    file_words(q + 60);
    overflow_words(q + 68);
    epilogue();
}

int main(void)
{
    init(RVA23_SUCCESSOR, DELEG | 0x10a0);
    tables(ROOT, PRIVPG, RESULT);
    enables();
    wrap(0);
    wrap(1);
    service();
    for (unsigned p = 0; p < 15; ++p)
        access_trial(p);
    for (unsigned chain = 0; chain < 5; ++chain)
        timing(chain);
    revoke(0);
    revoke(1);
    csr_write(0x323, 0);
    csr_write(0x32a, 0);
    csr_write(0x320, 0);
    publish();
}
