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

/* User state is saved in cached privileged memory. Never use a user stack
 * to handle a trap or use a vector instruction on a BRAM operand. */
#include "layout.h"

#define B_PHYS (FRAME0 + 128)
#define CONTEXT(j) DATA(0x81210000ul + (j) * 4096ul)
#define OWNER(j) ((volatile struct frame *) CONTEXT(j))
static unsigned owner;
static const unsigned pmm[] = {0, 2, 3};

static void prepare(unsigned j)
{
    static const unsigned vl[] = {5, 9, 7}, start[] = {1, 3, 2};
    static const unsigned vc[] = {0, 3, 6}, fc[] = {1, 72, 144};
    volatile struct frame *f = OWNER(j);
    volatile word *bank = CONTEXT(j) + 42;
    for (unsigned i = 0; i < 32; ++i) {
        f->x[i] = 0x9e37000000000000ul | (j << 16) | i;
        bank[i] = 0x3ff0000000000015ul | (j << 20) | (i << 8);
        for (unsigned b = 0; b < 32; ++b)
            ((volatile uint8_t *) (bank + 32))[32 * i + b] = 81 * j + 17 * i + 5 * b + 11;
    }
    f->x[0] = 0;
    f->x[2] = OUT + 4096;
    f->x[5] = (j ? TAG : 0) | (WINDOW + 64);
    f->x[6] = 8192;
    f->x[7] = 0;
    f->pc = phase ? U(op_spin) : U(op_cooperate);
    f->status = (csr_read(sstatus) & ~0x102ul) | UNITS;
    f->fcsr = fc[j];
    f->vstart = start[j];
    f->vl = vl[j];
    f->vtype = 16 + (j == 1);
    f->vcsr = vc[j];
    DATA(PRIVATE(j))[8] = 0x1122334400000050ul + j;
    DATA(PRIVATE(j))[9] = 0;
}

void start_owner(void)
{
    unsigned j = owner;
    activate(ROOT + 65536ul * j, j + 1, 0xf0ul | ((word) pmm[j] << 32));
    copy_words((volatile word *) &s_frame, CONTEXT(j), 42);
    /* The timer starts before the GPR restore and SRET. Allow cold DDR
     * fetches, translation and the tagged LD to finish before interrupting
     * the 8192-iteration loop, even on the first handoff. */
    delay = phase && entries < 3 ? 4096 : 0;
    deadline = POISON;
    restore_all(CONTEXT(j) + 42, &s_frame.fcsr);
}

word on_s(word time)
{
    if (id == 101 && phase == 7 && !entries) {
        require(s_frame.pc == U(site_dirty) && s_frame.cause == 8);
        remember(&s_frame);
        entries++;
        s_frame.pc += 4;
        return 1;
    }
    if (id != 100)
        return 0;
    disarm();
    unsigned j = owner;
    require(entries < 4 && !(s_frame.status & 0x100));
    if (entries >= 4)
        return 0;
    if (!entries)
        remember(&s_frame);
    if (entries == 3)
        require(s_frame.cause == 8 && s_frame.pc == U(site_exit));
    else if (phase)
        require(s_frame.cause == IRQ && s_frame.pc >= U(spin_begin) && s_frame.pc < U(spin_end) &&
                time >= deadline);
    else
        require(s_frame.pc == U(site_yield) && s_frame.cause == 8);

    volatile word *q = payload + 20 + 208 * entries;
    q[0] = j;
    q[1] = csr_read(satp);
    q[2] = csr_read(0x10a);
    q[3] = s_frame.x[5];
    q[4] = deadline;
    copy_words(q + 5, &s_frame.cause, 10);
    q[15] = time;
    copy_words(q + 16, s_frame.x, 32);
    save_all(CONTEXT(j) + 42);
    copy_words(q + 48, CONTEXT(j) + 42, 160);
    if (++entries == 4)
        return 0;
    if (!phase)
        s_frame.pc += 4;
    copy_words(CONTEXT(j), (volatile word *) &s_frame, 42);
    require(clobber() == ~0ul);
    owner = (j + 1) % 3;
    if (entries == 3)
        DATA(PRIVATE(owner))[9] = 1;
    start_owner();
    return 1;
}

static void gates(unsigned p)
{
    static char *const ops[] = {
        op_gate0, op_gate1, op_gate2, op_vector, op_vfp, op_fp, op_fp, op_dirty};
    static const word units[] = {0, 0, 0, 0x400, 0x600, 0, 0x4000, 0x4400};
    begin(101, p, 272);
    activate(ROOT, 1, 0xf0);
    for (unsigned i = 0; i < 160; i++)
        BANK[i] = POISON;
    BANK[0] = 0xffffffff3e800000ul;
    BANK[1] = 0xffffffff3f800000ul;
    BANK[2] = 0xffffffff3f000000ul;
    volatile uint32_t *v = (volatile uint32_t *) (BANK + 32);
    for (unsigned i = 0; i < 8; ++i) {
        v[8 * 8 + i] = 0xa5000000 + i;
        v[12 * 8 + i] = 0x3f800000;
        v[14 * 8 + i] = 0x3f000000;
        v[16 * 8 + i] = 0x9d000000 + i;
        ((volatile uint32_t *) B_PHYS)[i] = 0x3c000000 + 17 * i;
    }
    DATA(B_PHYS)[-1] = DATA(B_PHYS)[4] = POISON;
    word config[] = {0, 0, 8, 16, p == 4 ? 3 : 0};
    restore_all(BANK, config);
    csr_clear(mstatus, UNITS);
    csr_set(mstatus, units[p]);
    if (p == 3)
        DATA(RESULT)[12] = 0x123456789bfee1c4ul;
    enter(OUT, B, 0, POISON, U(ops[p]), 0);
    if (p == 3)
        require(DATA(RESULT)[13] == 0xffffffff9bfee1c4ul);
    csr_set(mstatus, UNITS);
    save_all(BANK);
    volatile word *q = payload + 20;
    q[0] = p == 3 ? DATA(RESULT)[0] : s_frame.x[5];
    q[1] = BANK[0];
    q[2] = s_before;
    q[3] = s_frame.status;
    q[4] = m_before;
    q[5] = m_frame.status;
    unsigned dest = p == 3 ? 9 : (p == 4 || p == 7 ? 16 : 8);
    copy_words(q + 6, BANK + 32 + 4 * dest, 4);
    q[10] = DATA(B_PHYS)[-1];
    q[11] = DATA(B_PHYS)[4];
    evidence(csr_read(fcsr));
    if (p == 7)
        entries++;
    finish();
}

int main(void)
{
    init(RVA23_SUCCESSOR, DELEG);
    for (unsigned j = 0; j < 3; ++j) {
        volatile word *pt = tables(ROOT + 65536ul * j, PRIVATE(j), STACK(j));
        if (!j)
            pt[10] = LEAF(0x81116000ul) | 0x43;
    }
    for (unsigned p = 0; p < 3; ++p) {
        begin(100, p, 6832);
        for (unsigned j = 0; j < 3; ++j)
            prepare(j);
        owner = p;
        activate(ROOT, 1, 0xf0);
        enter(0, 0, 0, 0, 0, 2);
        finish();
    }
    for (unsigned p = 0; p < 8; ++p)
        gates(p);
    static const word tags[] = {0, TAG, TAG, TAG | HIGH, TAG | HIGH, 1ul << 47, TAG, TAG};
    for (unsigned p = 0; p < 8; ++p) {
        begin(102, p, 240);
        word ptr = tags[p] | (p < 6 ? WINDOW + 64 : K);
        activate(ROOT, 1, 0xf0ul | ((word) pmm[p < 4 ? p / 2 : 2] << 32));
        word pa = p < 6 ? FRAME0 + 64 : 0x81116040ul;
        volatile word *span = DATA(pa - 2 * sizeof(word));
        span[0] = span[1] = span[3] = span[4] = POISON;
        span[2] = 0x1122334400000050ul;
        enter(OUT, ptr, 0, POISON, (word) op_load + (p == 7 ? 0 : U_ALIAS), p == 7);
        volatile word *q = payload + 20;
        q[0] = s_frame.x[11];
        q[1] = csr_read(0x10a);
        q[2] = s_frame.x[5];
        q[3] = POISON;
        copy_words(q + 4, span, 2);
        copy_words(q + 6, span + 3, 2);
        finish();
    }
    publish();
}
