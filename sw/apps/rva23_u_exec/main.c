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

/* Each operation runs with its own gate settings. Only the M driver
 * marshals the exception frames, results and protected memory into BRAM. */
#include "record.h"
#include "trap.h"
#include "uart.h"

#ifndef RVA23_SLICE
#define RVA23_SLICE 0
#endif

#define PTE(pa) (((word) (pa) >> 12) << 10)
#define TABLE(pa) ((volatile word *) (pa))
#define TW (1ul << 21)
#define CBO 0xf0ul
#define FROZEN 0x7fdul
#define TAG (1ul << 63)
#define BIT50 (1ul << 50)

volatile struct frame s_frame, m_frame;
static volatile struct header *const log_header = (volatile struct header *) SIGNATURE;
static word cursor;

void recursive_trap(void)
{
    uart_puts("<<FAIL>>");
    for (;;) {
    }
}

static void tables(void)
{
    /* The core has no PMP entries. Map only the leaf bodies at U aliases.
     * S uses identity mappings and never needs SUM. Root 1 has no MMIO. */
    const word mid = ROOT + 4096, leaf = ROOT + 8192;
    const word code_mid = ROOT + 12288, code_leaf = ROOT + 16384;
    for (unsigned i = 0; i < 5 * 512; ++i)
        TABLE(ROOT)[i] = 0;
    TABLE(ROOT)[0] = 0xcf;
    TABLE(ROOT)[2] = PTE(0x80000000ul) | 0xcf;
    TABLE(ROOT)[1] = PTE(mid) | 1;
    TABLE(mid)[0] = PTE(leaf) | 1;
    TABLE(leaf)[0] = PTE(FRAME0) | 0xd7;
    TABLE(leaf)[1] = PTE(FRAME1) | 0xd7;
    TABLE(leaf)[2] = PTE(SPARE) | 0xdf;
    for (word pa = (word) u_begin; pa < (word) u_end; pa += 4096) {
        TABLE(ROOT)[(pa + U_ALIAS) >> 30] = PTE(code_mid) | 1;
        TABLE(code_mid)[(pa >> 21) & 511] = PTE(code_leaf) | 1;
        TABLE(code_leaf)[(pa >> 12) & 511] = PTE(pa) | 0x5b;
    }
    __asm__ volatile("fence rw,rw" ::: "memory");
    csr_write(satp, (8ul << 60) | (ROOT >> 12));
    __asm__ volatile("sfence.vma\nfence.i" ::: "memory");
}

static void probe(unsigned id,
                  unsigned phase,
                  unsigned op,
                  unsigned outputs,
                  int memory,
                  word arg,
                  word other,
                  int supervisor)
{
    const unsigned words = 17 + outputs + 1 + (memory ? 24 : 0);
    const unsigned length = sizeof(struct record) + 8 * words;
    if (cursor + length + 8 > LIMIT)
        recursive_trap();
    volatile struct record *r = (volatile struct record *) cursor;
    r->id = id;
    r->phase = phase;
    r->ordinal = log_header->count++;
    r->length = length;
    cursor += length;
    for (unsigned i = 0; i <= outputs; ++i)
        TABLE(FRAME1)[i] = POISON;
    if (memory) {
        for (unsigned i = 0; i < 24; ++i)
            TABLE(FRAME0)[i] = 0x8877665544332211ul + i;
        if (id == 17 && phase >= 7) {
            /* Establish a distinct backing image before dirtying both sectors. */
            __asm__ volatile(".option push\n.option arch,+zicbom\n"
                             "cbo.flush (%0)\nfence\n.option pop" ::"r"(FRAME0 + 64)
                             : "memory");
            TABLE(FRAME0)[8] = 51;
            TABLE(FRAME0)[12] = 52;
        }
    }
    s_frame.cause = m_frame.cause = POISON;
    word before = csr_read(time);
    enter(supervisor ? FRAME1 : WINDOW + 4096,
          id == 10 ? WINDOW + 8192 : WINDOW + 64,
          arg,
          other,
          probes[op] + (supervisor ? 0 : U_ALIAS),
          supervisor);
    word after = csr_read(time);
    if (m_frame.cause != 9 || m_frame.pc != (word) return_m || (m_frame.status & 0x1800) != 0x800 ||
        s_frame.cause == POISON || !!(s_frame.status & 0x100) != supervisor)
        log_header->failures++;
    volatile word *p = r->data;
    *p++ = s_frame.cause;
    *p++ = s_frame.pc;
    *p++ = s_frame.tval;
    *p++ = s_frame.status;
    *p++ = s_frame.x[5];
    *p++ = m_frame.cause;
    *p++ = m_frame.pc;
    *p++ = m_frame.tval;
    *p++ = m_frame.status;
    *p++ = before;
    *p++ = after;
    *p++ = csr_read(0x30a);
    *p++ = csr_read(0x10a);
    *p++ = csr_read(mcounteren);
    *p++ = csr_read(scounteren);
    *p++ = csr_read(mcountinhibit);
    *p++ = s_frame.vlenb;
    for (unsigned i = 0; i <= outputs; ++i)
        *p++ = TABLE(FRAME1)[i];
    if (memory)
        for (unsigned i = 0; i < 24; ++i)
            *p++ = TABLE(FRAME0)[i];
}

static void counter_gates(unsigned bit, unsigned phase)
{
    for (unsigned mode = 0; mode < 4; ++mode) {
        /* Disable one level only. The S read ignores scounteren. */
        csr_write(mcounteren, mode & 1 ? 15 : 15 ^ (1ul << bit));
        csr_write(scounteren, mode & 1 ? 15 ^ (1ul << bit) : 15);
        probe(bit == 3 ? 9 : 8, phase + mode, 35 + bit, 1, 0, 0, 0, mode >> 1);
    }
    csr_write(mcounteren, 15);
    csr_write(scounteren, 15);
}

static void counters(void)
{
    csr_write(mcountinhibit, FROZEN);
    csr_write(mcycle, 0xabc0);
    csr_write(minstret, 0xabc2);
    csr_write(mhpmcounter3, 0xabc3);
    probe(8, 0, 8, 3, 0, 0, 0, 0);
    csr_write(mcountinhibit, FROZEN ^ 5);
    probe(8, 1, 8, 3, 0, 0, 0, 0);
    csr_write(mcountinhibit, FROZEN);
    csr_write(mcycle, 0xabc0);
    csr_write(minstret, 0xabc2);
    for (unsigned bit = 0; bit < 3; ++bit)
        counter_gates(bit, 2 + 4 * bit);
    for (unsigned trial = 0; trial < 3; ++trial) {
        csr_write(mhpmevent3, trial == 1 ? 0 : (1ul << 62) | 3);
        csr_write(mhpmcounter3, 0xabc3);
        csr_write(mcountinhibit, trial == 2 ? FROZEN : FROZEN ^ 8);
        probe(9, trial, 9, 2, 0, 0, 0, 0);
        csr_write(mcountinhibit, FROZEN);
    }
    counter_gates(3, 3);
    csr_write(mhpmevent3, 0);
    csr_write(mcountinhibit, 0);
}

static void policy(unsigned id, unsigned phase, unsigned op, word mask)
{
    for (unsigned level = 0; level < 2; ++level) {
        csr_write(0x30a, level ? CBO : CBO ^ mask);
        csr_write(0x10a, level ? CBO ^ mask : CBO);
        probe(id, phase + level, op, 0, 1, 0, 0, 0);
    }
    csr_write(0x30a, CBO);
    csr_write(0x10a, CBO);
}

static void run_cases(void)
{
    static const unsigned char outputs[] = {1, 3, 3, 2, 2, 1, 3, 5, 3, 2, 2, 2,   2, 2, 2, 2, 0,
                                            1, 0, 0, 2, 1, 6, 2, 1, 5, 4, 6, 128, 8, 4, 5, 0, 1};
    static const unsigned char offsets[] = {0, 31, 32, 63};
    for (unsigned id = 0; id < 34; ++id) {
        if (id == 8) {
            counters();
            ++id;
            continue;
        }
        if (id == 33)
            break;
        int memory =
            id == 0 || id == 2 || (id >= 11 && id <= 20) || id == 23 || id == 30 || id == 32;
        word arg = id == 10                 ? WINDOW + 8192
                   : id == 18               ? WINDOW + 12288
                   : (id == 21 || id == 25) ? 0x1234
                                            : 0;
        probe(id, 0, id, outputs[id], memory, arg, 0, 0);
        if (id == 17) {
            policy(17, 1, 39, 0x40);
            policy(17, 3, 40, 0x40);
            policy(17, 5, 41, 0x30);
            policy(17, 7, 41, 0x20);
            probe(17, 9, 41, 0, 1, 0, 0, 0);
        } else if (id == 19) {
            for (unsigned i = 1; i < 4; ++i)
                probe(19, i, 19, 0, 1, offsets[i], 0, 0);
            policy(19, 4, 42, 0x80);
        } else if (id == 21 || id == 25) {
            probe(id, 1, id, outputs[id], 0, ~arg, 0, 0);
        } else if (id == 29) {
            probe(29, 1, 34, 0, 0, 0, 0, 0);
        } else if (id == 32) {
            probe(32, 1, 43, 0, 1, 0, 0, 0);
            probe(32, 2, 44, 0, 1, 0, 0, 0);
            csr_set(mstatus, TW);
            for (unsigned op = 43; op <= 46; ++op)
                probe(32, op - 40, op, 0, 1, 0, 0, 0);
            csr_clear(mstatus, TW);
        }
    }
    csr_write(0x10a, CBO | (2ul << 32));
    probe(33, 0, 33, 1, 1, TAG, TAG >> 1, 0);
    csr_write(0x10a, CBO);
    probe(33, 1, 33, 1, 1, TAG, 0, 0);
    csr_write(0x10a, CBO | (2ul << 32));
    probe(33, 2, 33, 1, 1, TAG, BIT50, 0);
    csr_write(0x10a, CBO | (3ul << 32));
    probe(33, 3, 33, 1, 1, TAG, BIT50, 0);
    csr_write(0x10a, CBO);
    probe(33, 4, 33, 1, 1, 0, 0, 0);
}

int main(void)
{
    csr_write(mie, 0);
    csr_write(mtvec, (word) m_vector);
    csr_write(medeleg, (1 << 2) | (1 << 3) | (1 << 8) | (1 << 13) | (1 << 15));
    csr_clear(mstatus, TW | (1 << 19) | (1 << 20));
    csr_set(mstatus, 0x6600);
    csr_write(fcsr, 0);
    csr_write(mcounteren, 15);
    csr_write(scounteren, 15);
    csr_write(0x30a, CBO);
    csr_write(0x10a, CBO);
    for (word pa = SIGNATURE; pa < LIMIT; pa += 8)
        *TABLE(pa) = POISON;
    *log_header = (struct header){0x52564132, 1, 0, RVA23_SLICE, 0, 0, 0, 0};
    cursor = SIGNATURE + sizeof(struct header);
    tables();
    run_cases();
    csr_write(satp, 0);
    __asm__ volatile("sfence.vma" ::: "memory");
    log_header->bytes = cursor + 8 - SIGNATURE;
    __asm__ volatile("fence rw,rw" ::: "memory");
    *TABLE(cursor) = (0x454e4421ul << 32) | (uint32_t) ~log_header->count;
    __asm__ volatile("fence rw,rw" ::: "memory");
    uart_puts(log_header->failures ? "<<FAIL>>" : "<<PASS>>");
    for (;;) {
    }
}
