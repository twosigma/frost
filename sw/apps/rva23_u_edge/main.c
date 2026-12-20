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
static word ticks[16], attempt, nticks;
static unsigned reg;

static word operand(unsigned i)
{
    if (id == 302) {
        if (phase == 5)
            return FRAME0 + i * 512;
        return i < 3 ? FRAME0 + 4096 - 12 + 4 * i : SPARE + 4 * (i - 3);
    }
    if (id == 300 && phase == 5)
        return 0x81116040ul + 4 * i;
    if (id == 300 && phase == 6)
        return FRAME1 + 4 * i;
    return FRAME0 + 128 + 4 * i;
}

static void image(volatile word *dest)
{
    copy_words(dest, BANK + 32 + 4 * reg, 4);
    dest += 4;
    if (id == 302 && phase == 5) {
        for (unsigned i = 0; i < 8; i++)
            dest[i] = *DATA(operand(i));
    } else if (id == 302) {
        copy_words(dest, DATA(FRAME0 + 4080), 2);
        copy_words(dest + 2, DATA(SPARE), 3);
        copy_words(dest + 5, DATA(FRAME1), 3);
    } else if (id == 300 && phase == 8) {
        copy_words(dest, DATA(FETCH0 + 4064), 4);
        copy_words(dest + 4, DATA(FETCH1), 4);
    } else
        copy_words(dest, DATA(operand(0) - 16), 8);
}

static void seed(void)
{
    reg = id == 303 && phase == 10 ? 2 : (id == 301 || id == 302) && phase == 1 ? 12 : 8;
    for (unsigned i = 0; i < 160; i++)
        BANK[i] = POISON;
    BANK[0] = BOX;
    BANK[1] = 0xffffffff3f800000ul;
    BANK[2] = 0xffffffff33800000ul;
    if (id == 302 && phase != 5) {
        for (unsigned i = 0; i < 3; i++) {
            DATA(SPARE)[i] = 0x6767676767676767ul;
            DATA(FRAME1)[i] = 0x4545454545454545ul;
        }
        *DATA(FRAME0 + 4080) = 0x6767676767676767ul;
    } else if (id != 302) {
        for (unsigned i = 0; i < 8; i++)
            DATA(operand(0) - 16)[i] = 0x6767676767676767ul;
    }
    for (unsigned i = 0; i < 8; i++) {
        V(2, i) = V(8, i) = DEST(i);
        V(3, i) = i + 1;
        V(4, i) = 0x100 + i;
        V(12, i) = SRC(i);
        WORD32(RESULT + 64 + 4 * i) = DEST(i);
        WORD32(operand(i)) = reg == 12 ? DEST(i) : SRC(i);
        if (id == 302 && phase == 5)
            WORD32(operand(i) + 4) = 0x77000000 + i;
    }
    word fc = id == 303 && phase >= 2 && phase <= 7
                  ? 8 + ((phase >= 4 && phase <= 6 ? phase + 1 : 0) << 5)
                  : 0;
    word csrs[] = {fc, 0, 8, 16, 0};
    restore_all(BANK, csrs);
}

static void cold(void)
{
    seed();
    prepare_mask();
    *DATA(RESULT) = 0;
    for (unsigned i = 0; i < 8; i++)
        __asm__ volatile(
            ".option push\n.option arch,+zicbom\ncbo.flush (%0)\n.option pop" ::"r"(operand(i))
            : "memory");
    __asm__ volatile("fence rw,rw" ::: "memory");
}

static void next_attempt(void) __attribute__((noreturn));
static void next_attempt(void)
{
    if (attempt == nticks) {
        /* No miss is a success and no extra timer may be manufactured. */
        header->failures++;
        __asm__ volatile("j return_m");
        __builtin_unreachable();
    }
    evidence(attempt + 1);
    evidence(ticks[attempt]);
    cold();
    timed_arm(ticks[attempt++]);
}

void start_owner(void)
{
    word times[4];
    for (unsigned full = 0; full < 2; full++) {
        disarm();
        cold();
        if (!full)
            __asm__ volatile(
                ".option push\n.option arch,+v\nvsetivli zero,0,e32,m1,tu,mu\n.option pop");
        calibrate(times + 2 * full, FRAME0);
        disarm();
        save_all(BANK);
        for (unsigned i = 0; i < 8; i++)
            require(V(8, i) == (full ? SRC(i) : DEST(i)));
    }
    for (unsigned i = 0; i < 4; i++)
        evidence(times[i]);
    word empty = times[1] - times[0], full = times[3] - times[2];
    require(empty < full);
    attempt = nticks = 0;
    for (unsigned i = 1; i <= 16; i++) {
        word step = (full - empty) * i / 16;
        word delta = empty + (step ? step : 1);
        if (!nticks || ticks[nticks - 1] != delta)
            ticks[nticks++] = delta;
    }
    next_attempt();
}

static word timer(word time)
{
    word k = s_frame.vstart, pc = s_frame.pc;
    word arm = s_frame.x[28], due = s_frame.x[29];
    require(s_frame.cause == IRQ && !(s_frame.status & 256) && !s_frame.tval &&
            due == arm + ticks[attempt - 1] && time >= due && s_frame.vl == 8 &&
            s_frame.vtype == 16);
    unsigned kind = pc == U(site_stride) && k && k < 8          ? 2
                    : pc >= U(after_stride) && pc < U(wait_end) ? 1
                                                                : 0;
    if (!kind)
        require(!k && pc >= U(op_stride) && pc <= U(site_stride));
    if (kind == 1)
        require(!k);
    evidence(arm);
    evidence(due);
    evidence(time);
    frame_evidence(&s_frame);
    evidence(kind);
    evidence(mask_byte());
    image(payload + 28);
    for (unsigned i = 0; i < 12; i++)
        evidence(payload[28 + i]);
    if (kind != 2)
        next_attempt();
    require((s_frame.status & 0x600) == 0x600);
    remember(&s_frame);
    payload[20] = attempt;
    payload[21] = due;
    payload[22] = time;
    for (unsigned i = 0; i < k; i++)
        WORD32(operand(i)) = STALE(i);
    *DATA(RESULT) = 1;
    __asm__ volatile("fence rw,rw" ::: "memory");
    require(clobber() == ~0ul);
    restore_all(BANK, &s_frame.fcsr);
    return 1;
}

word on_s(word time)
{
    disarm();
    save_all(BANK);
    ++entries;
    if (id == 302 && phase == 5 && s_frame.cause == IRQ)
        return timer(time);
    if (entries == 1)
        remember(&s_frame);
    if (s_frame.cause == 8)
        return 0;
    if (id == 300 && phase >= 1 && phase <= 4) {
        char *const sites[] = {0, site_breakpoint, site_illegal, site_reserved, site_csr};
        require(entries == 1 && s_frame.pc == U(sites[phase]) &&
                s_frame.cause == (phase == 1 ? 3 : 2));
        s_frame.pc += phase == 4 ? 4 : 2;
    } else if (id == 300 && phase == 8) {
        require(entries == 1 && s_frame.pc == VA_F - 2 && s_frame.tval == VA_F &&
                s_frame.cause == 12);
        image(payload + 28);
        pt[5] = LEAF(FETCH1) | RX;
        sync_pages();
        evidence(pt[5]);
    } else if (id == 302 && phase < 2) {
        require(entries == 1 && s_frame.pc == (phase ? U(site_retry_store) : U(site_retry_load)) &&
                s_frame.tval == P && s_frame.cause == (phase ? 15 : 13) && s_frame.vstart == 3);
        image(payload + 28);
        evidence(mask_byte());
        for (unsigned i = 0; i < 3; i++)
            WORD32(operand(i)) = STALE(i);
        pt[1] = LEAF(SPARE) | RW;
        sync_pages();
        evidence(pt[1]);
        require(clobber() == ~0ul);
    } else
        return 0;
    restore_all(BANK, &s_frame.fcsr);
    return 1;
}

void on_m(void)
{
    if (id != 300 || phase != 7 || entries || m_frame.cause != 2 || m_frame.pc != U(site_illegal) ||
        m_frame.tval || (m_frame.status & 0x1800))
        recursive_trap();
    entries++;
    remember(&m_frame);
    evidence(m_frame.x[8]);
    m_frame.pc += 2;
}

static void trial(unsigned group, unsigned p, char *op)
{
    begin(group, p, 432);
    delegate(GROUPS ^ (group == 300 && p == 7 ? 4 : 0));
    pt[1] = group == 302 ? 0 : LEAF(FRAME1) | (group == 300 && p == 6 ? 0x53 : RW);
    pt[4] = pt[5] = 0;
    word base = B, arg = POISON, other = POISON, mode = 0;
    volatile word *q = payload + 20;
    seed();
    if (group == 300) {
        if (p == 2 || p == 7)
            arg = X8;
        if (p == 3)
            arg = X9;
        if (p == 5)
            base = K;
        if (p == 6)
            base = P;
        if (p == 8) {
            base = VA_F - 2;
            pt[4] = LEAF(FETCH0) | RX;
            for (unsigned i = 0; i < 4; i++) {
                DATA(FETCH0 + 4064)[i] = DATA(FETCH1)[i] = 0x6767676767676767ul;
            }
            for (unsigned i = 0; i < 8; i++)
                *(volatile uint8_t *) (i < 2 ? FETCH0 + 4094 + i : FETCH1 + i - 2) = split_code[i];
            evidence(pt[4]);
            evidence(pt[5]);
        }
        if (p == 9)
            mode = 1;
    } else if (group == 301) {
        if (p == 3)
            base = WINDOW + 0x6000;
        arg = p == 3 ? 0 : 7;
        other = p == 3 ? 0 : p == 2 ? 7 : 3;
    } else if (group == 302) {
        base = p == 4 ? P : P - 12;
        if (p == 5)
            mode = 2;
    } else if (p == 8 || p == 9)
        arg = p == 8 ? 0x110 : 0x10;
    activate(ROOT, 1, 0xf0);
    image(q + 8);
    enter(OUT, base, arg, other, (word) op + (mode == 1 ? 0 : U_ALIAS), mode);
    if (group == 300 && p == 7)
        delegate(GROUPS);
    if (group == 301 || (group == 302 && p != 3 && p != 4))
        q[3] = mask_byte();
    if (group == 300) {
        q[4] = arg;
        q[5] = p == 2 || p == 7 ? s_frame.x[8] : p == 3 ? s_frame.x[9] : s_frame.x[5];
    } else if (group == 303) {
        if (p < 2) {
            q[4] = p ? 7 : 0x1234;
            q[5] = *DATA(RESULT);
        } else if (p <= 7) {
            q[4] = BOX;
            q[5] = BANK[0];
        }
    }
    q[6] = s_frame.vl;
    q[7] = s_frame.vstart;
    image(q + 20);
    finish();
}

int main(void)
{
    init(RVA23_SUCCESSOR, GROUPS);
    pt = tables(ROOT, FRAME0, RESULT);
    pt[10] = LEAF(0x81116000ul) | 0x43;
    unsigned index = 0;
    const unsigned counts[] = {10, 4, 6, 11};
    for (unsigned i = 0; i < 4; i++)
        for (unsigned p = 0; p < counts[i]; p++)
            trial(300 + i, p, ops[index++]);
    publish();
}
