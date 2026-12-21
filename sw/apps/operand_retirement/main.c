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

/* Sscounterenw and Sscofpmf with the instructions that retire while the counters run.
 *
 * Cases 700 and 701 enter an isolated S or U body by MRET from machine mode, so nothing but the
 * body retires below M while counters 3 (retired branches) and 10 (retired instructions) are
 * released with MINH set. Machine mode then freezes every counter and snapshots the counters, event
 * words, overflow shadow, pending bit and the return trap. Case 720 checks which counter-enable
 * bits are writable from M and from S. Case 710 runs the counter reads through the shared harness
 * from U and S mode with both overflow indications live. The checker derives every expected word.
 */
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
    csr_write(0x323, 0);
    csr_write(0x32a, 0);
    csr_write(0x320, 0);
    publish();
}
