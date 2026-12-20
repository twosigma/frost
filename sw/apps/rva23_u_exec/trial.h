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

/* Single-hart successor driver. Only privileged code has access to the log. */
#ifndef RVA23_TRIAL_H
#define RVA23_TRIAL_H
#include "record.h"
#include "trap.h"
#include "uart.h"

#define DATA(pa) ((volatile word *) (pa))
#define LEAF(pa) (((word) (pa) >> 12) << 10)
#define RW 0xd7ul
#define RX 0x5bul
#define P (WINDOW + 4096)
#define B (WINDOW + 128)
#define K (WINDOW + 0xa040)
#define RESULT 0x81113000ul
#define OUT (WINDOW + 0x3000)
#define IRQ ((1ul << 63) | 5)
#define STCE (1ul << 63)
#define UNITS 0x6600ul
#define DELEG 0xa10cul
#define U(name) ((word) (name) + U_ALIAS)

volatile struct frame s_frame, m_frame;
static volatile struct frame primary;
volatile word m_before, s_before;
static volatile struct header *const header = (volatile struct header *) SIGNATURE;
static volatile word *payload;
static word cursor, token, entries;
static unsigned id, phase;
extern void trial_begin(word), trial_end(word), evidence(word);

void recursive_trap(void)
{
    uart_puts("<<FAIL>>");
    for (;;) {
    }
}

static inline void require(int ok)
{
    if (!ok)
        ++header->failures;
}

static inline void copy_words(volatile word *to, const volatile word *from, unsigned n)
{
    while (n--)
        *to++ = *from++;
}

static inline void remember(const volatile struct frame *f)
{
    copy_words((volatile word *) &primary, (const volatile word *) f, sizeof(primary) / 8);
}

static inline void sync_pages(void)
{
    __asm__ volatile("fence rw,rw\nsfence.vma\nfence.i" ::: "memory");
}

static inline void delegate(word bits)
{
    csr_write(medeleg, bits);
    require(csr_read(medeleg) == bits);
}

static volatile word *tables(word root, word private_pa, word result)
{
    const word mid = root + 4096, leaf = root + 8192;
    for (unsigned i = 0; i < 5 * 512; ++i)
        DATA(root)[i] = 0;
    DATA(root)[0] = 0xcf;
    DATA(root)[2] = LEAF(0x80000000ul) | 0xcf;
    DATA(root)[1] = LEAF(mid) | 1;
    DATA(mid)[0] = LEAF(leaf) | 1;
    DATA(leaf)[0] = LEAF(private_pa) | RW;
    DATA(leaf)[3] = LEAF(result) | RW;
    for (word pa = (word) u_begin; pa < (word) u_end; pa += 4096) {
        DATA(root)[U(pa) >> 30] = LEAF(root + 12288) | 1;
        DATA(root + 12288)[(pa >> 21) & 511] = LEAF(root + 16384) | 1;
        DATA(root + 16384)[(pa >> 12) & 511] = LEAF(pa) | RX;
    }
    return DATA(leaf);
}

static inline void activate(word root, word asid, word env)
{
    word satp_value = (8ul << 60) | (asid << 44) | (root >> 12);
    __asm__ volatile("fence rw,rw" ::: "memory");
    csr_write(satp, satp_value);
    csr_write(0x10a, env);
    sync_pages();
    require(csr_read(satp) == satp_value && csr_read(0x10a) == env);
}

static void init(unsigned suite, word deleg)
{
    csr_write(mie, 0);
    csr_write(mtvec, (word) m_vector);
    csr_clear(mstatus, (1ul << 21) | (3ul << 18) | 0xa);
    csr_set(mstatus, UNITS);
    csr_write(mcounteren, 2);
    csr_write(scounteren, 2);
    csr_set(0x30c, 1ul << 62);
    csr_write(0x30a, STCE | 0xf0);
    csr_write(0x14d, ~0ul);
    csr_write(mideleg, 32);
    for (word pa = SIGNATURE; pa < LIMIT; pa += 8)
        *DATA(pa) = POISON;
    *header = (struct header) {0x52564132, 1, suite, RVA23_SLICE, 0, 0, 0, 0};
    cursor = SIGNATURE + sizeof(*header);
    delegate(deleg);
}

static void begin(unsigned group, unsigned test, unsigned bytes)
{
    id = group;
    phase = test;
    entries = 0;
    unsigned ordinal = header->count++;
    token = ((word) id << 32) | (phase << 16) | ordinal;
    trial_begin(token);
    volatile struct record *r = (volatile struct record *) cursor;
    if (cursor + bytes + 8 > LIMIT)
        recursive_trap();
    r->id = id;
    r->phase = phase;
    r->ordinal = ordinal;
    r->length = bytes;
    cursor += bytes;
    payload = r->data;
    for (unsigned i = 0; i < 32; ++i)
        DATA(RESULT)[i] = POISON;
    csr_set(mstatus, UNITS);
    csr_write(fcsr, 0);
    csr_write(0x008, 0);
    csr_write(0x00f, 0);
    __asm__ volatile(".option push\n.option arch,+v\nvsetivli zero,8,e32,m1,tu,mu\n.option pop");
}

static void finish(void)
{
    if (!entries) {
        remember(&s_frame);
        entries = 1;
    }
    require(m_frame.cause == 9 && m_frame.pc == (word) return_m &&
            (m_frame.status & 0x1800) == 0x800 && !m_frame.tval);
    copy_words(payload, &primary.cause, 10);
    copy_words(payload + 10, &s_frame.cause, 4);
    copy_words(payload + 14, &m_frame.cause, 4);
    payload[18] = entries;
    payload[19] = (!!(primary.status & 0x6000)) | (!!(primary.status & 0x600) << 1);
    trial_end(token);
}

static void publish(void)
{
    csr_write(satp, 0);
    sync_pages();
    header->bytes = cursor + 8 - SIGNATURE;
    __asm__ volatile("fence rw,rw" ::: "memory");
    *DATA(cursor) = (0x454e4421ul << 32) | (uint32_t) ~header->count;
    __asm__ volatile("fence rw,rw" ::: "memory");
    uart_puts(header->failures ? "<<FAIL>>" : "<<PASS>>");
    for (;;) {
    }
}
#endif
