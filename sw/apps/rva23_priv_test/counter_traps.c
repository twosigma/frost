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

/* X3 DDR companion for the counter and supervisor properties. Each call to
 * probe returns through an M trap. The host compares the raw register and
 * memory values with an independent signature, including all entry PCs. */
#include "imsic.h"
#include "trap.h"
#include "uart.h"

#define S (1ul << 11)
#define U 0ul
#define SIE (1ul << 1)
#define SPIE (1ul << 5)
#define SPP (1ul << 8)
#define TW (1ul << 21)
#define TSR (1ul << 22)
#define STIP (1ul << 5)
#define SEIP (1ul << 9)
#define LCOFIP (1ul << 13)
#define STCE (1ul << 63)
#define MINH (1ul << 62)
#define SINH (1ul << 61)
#define UINH (1ul << 60)
#define TM (1ul << 1)

typedef unsigned long word;
extern char vectors[], counted[], counters[], enables[], breakpoint[], wait_for_irq[];
extern char return_from_s[];
extern char compare_read[], compare_write[], timed_wait[], resume[], load_word[], store_word[];
extern char itlb_page_a[], itlb_page_b[];
extern volatile word *probe(word arg, const char *pc, word status, volatile word *cursor);

/* link_ddr.ld keeps this end of low RAM free below the stack. */
static volatile word *const signature = (volatile word *) 0x18000;
static volatile word *out;

static void run(word status, const char *pc, word arg)
{
    out = probe(arg, pc, status, out);
    signature[0]++;
}

static void events(void)
{
    /* Exclude the M driver. Repeat the same U loop with the branch event
     * deselected, counting, and selected but stopped by mcountinhibit. */
    csr_write(mcountinhibit, 1ul << 9);
    csr_write(mhpmevent9, 9ul);
    csr_write(mhpmcounter9, 0x99ul);
    csr_write(mhpmevent10, MINH | 10);
    for (unsigned trial = 0; trial < 4; trial++) {
        if (trial == 3)
            csr_set(mcountinhibit, 1ul << 3);
        csr_write(mhpmevent3, trial == 1 ? 0ul : MINH | 3);
        csr_write(mhpmcounter3, 0ul);
        csr_write(mhpmcounter10, 0ul);
        run(trial ? U : S, counted, trial ? 3 : 7);
        *out++ = csr_read(mhpmevent3);
        *out++ = csr_read(mhpmevent9);
        *out++ = csr_read(mhpmevent10);
        *out++ = csr_read(mcountinhibit);
        *out++ = csr_read(mhpmcounter3);
        *out++ = csr_read(mhpmcounter9);
        *out++ = csr_read(mhpmcounter10);
    }
    csr_write(mhpmevent3, 0ul);
    csr_write(mhpmevent9, 0ul);
    csr_write(mhpmevent10, 0ul);
    csr_write(mcountinhibit, 0ul);
}

static void overflow_state(void)
{
    *out++ = csr_read(mhpmcounter3);
    *out++ = csr_read(mhpmevent3);
    *out++ = csr_read(0xda0);
    *out++ = csr_read(mip) & LCOFIP;
}

static void deliver_overflow(void)
{
    /* Exclude the S handler's branches from the measured loop. */
    csr_write(mcountinhibit, 1ul << 3);
    csr_write(mie, LCOFIP);
    run(S | SIE, resume, 0x40);
    csr_write(mie, 0ul);
    overflow_state();
    csr_write(mcountinhibit, 0ul);
}

static void overflow(void)
{
    csr_write(mideleg, LCOFIP);
    csr_write(mcounteren, 1ul << 3);
    for (unsigned mode = 0; mode < 2; mode++) {
        word event = MINH | (mode ? UINH : SINH) | 3;
        csr_write(mhpmevent3, event);
        csr_write(mhpmcounter3, -7ul);
        run(mode ? U : S, counted, 7); /* filtered */
        overflow_state();
        run(mode ? S : U, counted, 7); /* wraps on the last branch */
        overflow_state();

        /* Clear pending first. Another wrap with OF set must stay quiet. */
        deliver_overflow();
        csr_write(mhpmcounter3, -7ul);
        run(mode ? S : U, counted, 7);
        overflow_state();
        csr_write(mhpmevent3, event);
        overflow_state();

        /* After rearming, clear OF first. The new request must still
         * reach S, now with scountovf already clear on entry. */
        csr_write(mhpmcounter3, -7ul);
        run(mode ? S : U, counted, 7);
        overflow_state();
        csr_write(mhpmevent3, event);
        overflow_state();
        deliver_overflow();
    }
    csr_write(mhpmevent3, 0ul);
    csr_write(mideleg, 0ul);
    csr_write(mcounteren, 0x7fful);
}

static void counter_gates(void)
{
    word saved_m = csr_read(mcounteren);
    word saved_s = csr_read(scounteren);
    word saved_inhibit = csr_read(mcountinhibit);
    csr_write(mcountinhibit, 0x7fdul);
    /* Distinct values catch a read from the wrong enabled shadow. */
    csr_write(mcycle, 0xabc0ul);
    csr_write(minstret, 0xabc2ul);
    csr_write(mhpmcounter3, 0xabc3ul);
    csr_write(mhpmcounter4, 0xabc4ul);
    csr_write(mhpmcounter5, 0xabc5ul);
    csr_write(mhpmcounter6, 0xabc6ul);
    csr_write(mhpmcounter7, 0xabc7ul);
    csr_write(mhpmcounter8, 0xabc8ul);
    csr_write(mhpmcounter9, 0xabc9ul);
    csr_write(mhpmcounter10, 0xabcaul);
    for (unsigned bit = 0; bit < 32; bit++) {
        word selected = 1ul << bit;
        word other = 1ul << ((bit + 1) % 11);
        /* For HPM11..31, even writing both enables must leave them zero. */
        for (unsigned gates = bit < 11 ? 0 : 3; gates < 4; gates++) {
            csr_write(mcounteren, gates & 2 ? selected : other);
            run(S, enables, gates & 1 ? selected : other);
            *out++ = csr_read(mcounteren);
            *out++ = csr_read(scounteren);
            for (unsigned mode = 0; mode < 2; mode++) {
                if (bit == 1)
                    *out++ = csr_read(time);
                run(mode ? S : U, &counters[8 * bit], 0x55);
                if (bit == 1)
                    *out++ = csr_read(time);
            }
        }
    }
    csr_write(mcounteren, saved_m);
    csr_write(scounteren, saved_s);
    csr_write(mcountinhibit, saved_inhibit);
    *out++ = csr_read(mcounteren);
    *out++ = csr_read(scounteren);
    *out++ = csr_read(mcountinhibit);
}

static void supervisor(void)
{
    for (unsigned vector = 0; vector < 2; vector++) {
        csr_write(stvec, (word) vectors | vector);
        for (unsigned delegate = 0; delegate < 2; delegate++) {
            csr_write(medeleg, delegate << 3);
            /* Seed SPP and SPIE opposite to the expected entry bits. */
            run(S | SPIE, breakpoint, 0x60);
            run(U | SPP | SIE, breakpoint, 0x70);
        }
    }
    csr_write(medeleg, 0ul);
    csr_write(stvec, (word) vectors);
    csr_set(mip, 2ul); /* Masked SSIP wakes a legal S WFI. */
    run(S, wait_for_irq, 0x80);
    run(S | TW, wait_for_irq, 0x80);
    run(U, wait_for_irq, 0x80);
    /* Delegate the same illegal WFIs. The S handler skips the instruction
     * and returns to the original mode with its interrupt state restored. */
    csr_write(medeleg, 1ul << 2);
    run(S | TW | SIE, wait_for_irq, 0x80);
    run(U | SPP | SPIE, wait_for_irq, 0x80);
    csr_write(medeleg, 0ul);
    csr_clear(mip, 2ul);

    /* Exercise SRET without relying on an earlier trap to set up sepc,
     * SPP or SPIE. An ECALL at the destination identifies the new mode. */
    csr_write(sepc, (word) resume);
    run(S | SPP | SPIE, return_from_s, 0xa0);
    run(S | SIE, return_from_s, 0xa0);
    run(S | TSR | SPP | SPIE, return_from_s, 0xa0);
    run(U | SPP | SPIE, return_from_s, 0xa0);
}

static void timer_gates(void)
{
    word saved_m = csr_read(mcounteren);
    word saved_s = csr_read(scounteren);
    for (unsigned gates = 0; gates < 8; gates++) {
        csr_write(0x30a, gates & 4 ? STCE : 0ul);
        csr_write(mcounteren, gates & 2 ? TM : 0ul);
        csr_write(scounteren, gates & 1 ? TM : 0ul);
        /* STCE selects the comparator even when the TM bits prevent
         * software access. Test an expired and a future deadline. */
        csr_write(0x14d, 0ul);
        *out++ = csr_read(0x30a) & STCE;
        *out++ = csr_read(mcounteren);
        *out++ = csr_read(scounteren);
        *out++ = csr_read(mip) & STIP;
        for (unsigned mode = 0; mode < 2; mode++) {
            csr_write(0x14d, 0x6000111122223333ul);
            run(mode ? S : U, compare_read, 0x55);
            *out++ = csr_read(mip) & STIP;
            run(mode ? S : U, compare_write, 0x7000444455556666ul);
            *out++ = csr_read(0x14d);
        }
    }
    csr_write(mcounteren, saved_m);
    csr_write(scounteren, saved_s);
    *out++ = csr_read(mcounteren);
    *out++ = csr_read(scounteren);
}

static void interrupts(void)
{
    /* As in imsic_msi_test, grant S interrupt-file access and use the
     * actual message page. The timer is driven by mtime throughout. */
    csr_write(0x30c, 0x1c00000000000000ul);
    csr_write(0x30a, STCE);
    csr_write(mideleg, STIP | SEIP);
    csr_write(mie, STIP | SEIP);
    imsic_write(1, IMSIC_EIE0, 1ul << 11);
    imsic_write(1, IMSIC_EIDELIVERY, 1);
    run(S | SIE, timed_wait, 0x55);
    *out++ = csr_read(time);
    for (unsigned vector = 0; vector < 2; vector++) {
        csr_write(stvec, (word) vectors | vector);
        csr_write(0x14d, 0ul);
        imsic_send(1, 0, 11);
        for (unsigned i = 0; i < 2000; i++)
            if ((csr_read(mip) & (SEIP | STIP)) == (SEIP | STIP))
                break;
        *out++ = csr_read(mip) & (SEIP | STIP);
        *out++ = csr_read(time);
        run(S | SIE, resume, 0x90);
        *out++ = csr_read(time);
        *out++ = csr_read(mip) & (SEIP | STIP);
        *out++ = csr_read(0x14d);
        *out++ = imsic_top(1);
    }
    imsic_write(1, IMSIC_EIDELIVERY, 0);
    imsic_write(1, IMSIC_EIE0, 0);
    csr_write(mie, 0ul);
    csr_write(mideleg, 0ul);
    csr_write(0x30a, 0ul);
    csr_write(0x30c, 0ul);
}

#define PPN(pa) (((word) (pa) >> 12) << 10)
#define V 1ul
#define R 2ul
#define W 4ul
#define X 8ul
#define A 64ul
#define D 128ul

static void faults(void)
{
    volatile word *root = (volatile word *) 0x81000000ul;
    volatile word *middle = (volatile word *) 0x81001000ul;
    volatile word *leaf = (volatile word *) 0x81002000ul;
    volatile word *data = (volatile word *) 0x81100000ul;
    for (unsigned i = 0; i < 512; i++)
        root[i] = middle[i] = leaf[i] = 0;
    /* Low BRAM and the DDR handler remain identity mapped. */
    root[0] = V | R | W | A | D;
    root[2] = PPN(0x80000000ul) | V | R | W | X | A | D;
    root[1] = PPN(middle) | V;
    middle[0] = PPN(leaf) | V;
    leaf[2] = PPN(itlb_page_a) | V | R | X | A;
    csr_write(stvec, (word) vectors);
    csr_write(medeleg, (1ul << 12) | (1ul << 13) | (1ul << 15));
    csr_write(satp, (8ul << 60) | ((word) root >> 12));
    for (unsigned deny = 0; deny < 2; deny++) {
        data[7] = 0x1234567887654321ul;
        data[9] = 0xdeadbeeful;
        leaf[1] = PPN(data) | V | A | D | (deny ? X : R | W);
        __asm__ volatile("sfence.vma" ::: "memory");
        run(S, load_word, 0x40001038);
        leaf[1] = PPN(data) | V | A | D | R | (deny ? 0 : W);
        leaf[3] = deny ? 0 : PPN(itlb_page_b) | V | R | X | A;
        __asm__ volatile("sfence.vma" ::: "memory");
        run(S, store_word, 0x40001048);
        *out++ = data[9];
        /* The second half of ADDI and the ECALL are in itlb_page_b. */
        run(S, (const char *) 0x40002ffe, 0x55);
    }
    /* Both leaves are valid. Move the execute denial from the second
     * halfword to the first without moving the instruction. */
    leaf[3] = PPN(itlb_page_b) | V | R | A;
    __asm__ volatile("sfence.vma" ::: "memory");
    run(S, (const char *) 0x40002ffe, 0x55);
    leaf[2] = PPN(itlb_page_a) | V | R | A;
    leaf[3] = PPN(itlb_page_b) | V | R | X | A;
    __asm__ volatile("sfence.vma" ::: "memory");
    run(S, (const char *) 0x40002ffe, 0x55);
    csr_write(satp, 0ul);
    __asm__ volatile("sfence.vma" ::: "memory");
}

int main(void)
{
    csr_write(mie, 0ul);
    csr_write(mideleg, 0ul);
    csr_write(medeleg, 0ul);
    csr_write(stvec, (word) vectors);
    signature[0] = 0;
    out = signature + 2;
    *out++ = csr_read(misa) & (1ul << 21);
    csr_set(mstatus, 1ul << 9);
    *out++ = csr_read(0xc22); /* vlenb */
    csr_clear(mstatus, 3ul << 9);
    events();
    overflow();
    counter_gates();
    supervisor();
    timer_gates();
    interrupts();
    faults();
    signature[1] = out - (signature + 2);
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    uart_puts("<<SIGNATURE>>\r\n");
    for (;;) {
    }
}
