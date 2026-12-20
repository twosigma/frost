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
static word pa(unsigned i)
{
    if (id == 200) {
        if (phase == 3 || phase == 9)
            return i < 64 ? FRAME0 + 4096 - 64 + i : FRAME1 + i - 64;
        if (phase == 7 || phase == 8)
            return LOW + i;
    }
    if (id == 204) {
        if (phase == 1 || phase == 2)
            return i < 64 ? SRC + i : DST + i - 64;
        if (phase == 3)
            return SPARE + i;
    }
    return BLOCK - 64 + i;
}

static void dma(unsigned fill)
{
    dma_engine_setup(SRC, DST, 64, fill, fill ? 0xa3000100 : 0, 0, 0);
    dma_engine_start();
    word status = 0;
    for (unsigned i = 0; i < 16384; i++) {
        status = dma_engine_status();
        if (!(status & DMA_ENGINE_STATUS_BUSY))
            break;
    }
    __asm__ volatile("fence i,rw" ::: "memory");
    require(status == 2 && dma_engine_read(DMA_ENGINE_LINES) == 2);
    payload[24] = status;
    if (!fill)
        for (unsigned i = 0; i < 8; i++)
            evidence(DATA(DST)[i]);
    dma_engine_ack();
    require(!dma_engine_status());
}

static void trial(unsigned group, unsigned p, unsigned index)
{
    begin(group, p, 432);
    volatile word *q = payload + 20;
    word addr = B, arg = WINDOW + 0xb000, menv = 0xf0, senv = 0xf0;
    pt[1] = LEAF(FRAME1) | RW;
    pt[2] = pt[4] = pt[6] = pt[7] = pt[8] = pt[9] = 0;
    for (unsigned i = 0; i < 192; i += 8) {
        word v = 0;
        for (unsigned j = 0; j < 8; j++)
            v |= (word) (uint8_t) (0x3b + 29 * (i + j)) << (j * 8);
        *DATA(pa(i)) = v;
    }
    if (group == 200) {
        static const word addresses[] = {B + 1,
                                         B + 29,
                                         B + 61,
                                         P - 3,
                                         B + 1,
                                         B + 29,
                                         B + 29,
                                         WINDOW + 0x6001,
                                         WINDOW + 0x6001,
                                         P - 3};
        addr = addresses[p];
        /* Make sign extension observable. The default top byte is 0x1b. */
        if (p == 1)
            *(volatile uint8_t *) (BLOCK + 32) |= 0x80;
        if (p == 7 || p == 8)
            pt[6] = LEAF(LOW) | RW;
        if (p == 9)
            pt[1] = LEAF(FRAME1) | 0x53;
        if (p == 5 || p == 6) {
            volatile uint32_t *v = (volatile uint32_t *) (RESULT + 64);
            for (unsigned i = 0; i < 8; i++)
                v[i] = p == 5 ? 0xa5000000 + i : 0x3c000000 + 17 * i;
        }
    } else if (group == 201) {
        *DATA(BLOCK) = 0xdeadbeef80000002ul;
    } else if (group == 202) {
        if (p >= 3 && p <= 5) {
            addr = B + 1;
            arg = B;
        }
        if (p == 7) {
            pt[7] = LEAF(FRAME0) | RW;
            arg = WINDOW + 0x7080;
        }
        __asm__ volatile("sc.d zero,zero,(%0)" ::"r"(RESULT + 192) : "memory");
    } else if (group == 203) {
        if (p < 4)
            addr += (word[]){0, 31, 32, 63}[p];
        if (p >= 4 && p <= 7) {
            __asm__ volatile(
                ".option push\n.option arch,+zicbom\ncbo.flush (%0)\nfence\n.option pop" ::"r"(
                    BLOCK)
                : "memory");
            DATA(BLOCK)[0] = 51;
            DATA(BLOCK)[4] = 52;
        }
        if (p == 7)
            senv ^= 0x20;
        if (p == 8)
            senv ^= 0x80;
        if (p == 9)
            menv ^= 0x40;
        if (p == 10)
            senv ^= 0x30;
    } else if (p == 0)
        *(volatile uint32_t *) (BLOCK + 64) = 0;
    else if (p <= 2) {
        pt[8] = LEAF(SRC) | RW;
        pt[9] = LEAF(DST) | RW;
        addr = WINDOW + (p == 1 ? 0x8000 : 0x9000);
        if (p == 2)
            dma(1);
    } else {
        addr = EXEC;
        arg = WRITE;
        pt[2] = LEAF(SPARE) | RX;
        pt[4] = LEAF(SPARE) | RW;
        evidence(pt[2]);
        evidence(pt[4]);
    }
    csr_write(0x30a, menv);
    activate(ROOT, 1, senv);
    require(csr_read(0x30a) == menv);
    enter(OUT, addr, arg, POISON, U(ops[index]), 0);
    if (group == 204 && p == 1)
        dma(0);
    volatile word *out = DATA(RESULT);
    if (group <= 202) {
        if (group == 200 && p == 5)
            copy_words(q, out, 8);
        else {
            q[0] = s_frame.x[5];
            q[3] = POISON;
            q[7] = *DATA(pa(184));
            if (group == 200) {
                if (p < 5) {
                    q[0] = out[0];
                    unsigned width = p == 0 ? 2 : p == 1 || p == 4 ? 4 : 8;
                    unsigned offset = p == 3 ? 61 : addr - B + 64;
                    word installed = 0;
                    for (unsigned i = 0; i < width; ++i)
                        installed |= (word) * (volatile uint8_t *) pa(offset + i) << (8 * i);
                    q[1] = installed;
                    if (p == 4)
                        q[6] = s_frame.fcsr;
                }
                if (p == 6) {
                    q[0] = POISON;
                    q[4] = out[4];
                    q[5] = s_frame.vl;
                }
            } else if (group == 201)
                q[1] = p & 1 ? *DATA(BLOCK) : *(volatile uint32_t *) BLOCK;
            else if (p < 3 || p == 7) {
                q[1] = p == 2 ? out[1] : p ? *DATA(BLOCK) : *(volatile uint32_t *) BLOCK;
                q[2] = out[2];
                if (p == 7) {
                    evidence(out[3]);
                    evidence(out[4]);
                }
            }
        }
    } else if (group == 203) {
        q[0] = csr_read(0x30a);
        q[1] = csr_read(0x10a);
        q[2] = B;
        q[3] = out[3];
        q[4] = out[4];
        q[5] = *DATA(pa(184));
    } else {
        q[0] = p == 3 ? WRITE : p ? SRC : B;
        q[1] = p == 3 ? EXEC : p ? DST : B + 64;
        q[2] = 64;
        q[3] = p == 0 ? out[3] : p == 3 ? POISON : p - 1;
        q[5] = out[5];
        q[6] = out[6];
        q[7] = *DATA(pa(184));
        if (p == 2)
            for (unsigned i = 0; i < 8; i++)
                evidence(out[8 + i]);
    }
    if (group == 204 && p == 3) {
        copy_words(q + 8, out + 8, 16);
        copy_words(q + 24, DATA(SPARE + 128), 8);
        for (unsigned i = 0; i < 8; i++)
            evidence(DATA(SPARE)[i]);
    } else {
        for (unsigned i = 0; i < 24; i++)
            q[8 + i] = *DATA(pa(8 * i));
    }
    finish();
}

int main(void)
{
    init(RVA23_SUCCESSOR, DELEG | 0x50);
    pt = tables(ROOT, FRAME0, RESULT);
    unsigned index = 0;
    const unsigned counts[] = {10, 18, 8, 12, 4};
    for (unsigned i = 0; i < 5; i++)
        for (unsigned p = 0; p < counts[i]; p++)
            trial(200 + i, p, index++);
    publish();
}
