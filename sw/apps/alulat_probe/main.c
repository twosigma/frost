/*
 * Copyright (c) 2026 John Goodacre.
 *
 * Dependent-ALU latency probe. Each chain is 16 groups of 32 dependent
 * operations; the result is cycles per operation in hundredths. INT_RS
 * issues an operation on a single-cycle ALU result back to back, so a chain
 * of adds, subtracts, logic operations, W forms or shifts takes about one
 * cycle per operation (1.01 to 1.09 measured). Two independent add chains
 * take 1.02 cycles per operation: port 1 issues no entry that is ready only
 * through a wakeup lane. Check both results, retirement and minimum cycles.
 * ALULAT_LIMITS adds the cycle ceilings.
 */
#include "uart.h"

struct result {
    unsigned long t4, t5, retired;
};
typedef unsigned long chain(unsigned long groups, unsigned long id, struct result *out);
extern chain add_chain, addi_chain, xor_chain, addw_chain, sub_chain, mix_chain, pair_chain,
    slli_chain;

#define GROUPS 16ul

/* Limits in hundredths of a cycle per operation. */
#ifndef LIMIT_WAKE
#define LIMIT_WAKE 110 /* one dependent operation per cycle (1.09 measured) */
#endif
#ifndef LIMIT_PAIR
#define LIMIT_PAIR 105 /* two independent chains (1.02 measured) */
#endif

struct probe {
    const char *name;
    chain *run;
    unsigned long ops_per_group;
    unsigned long limit;
    unsigned long t4, t5;
};

/* 512 steps starting at t4=1, t5=2. Each mix step adds eight to t4. */
static const struct probe probes[] = {
    {"add", add_chain, 32, LIMIT_WAKE, 1537, 2},
    {"addi", addi_chain, 32, LIMIT_WAKE, 513, 2},
    {"xor", xor_chain, 32, LIMIT_WAKE, 1, 2},
    {"addw", addw_chain, 32, LIMIT_WAKE, 1537, 2},
    {"sub", sub_chain, 32, LIMIT_WAKE, 1ul - 1536, 2},
    {"mix", mix_chain, 192, LIMIT_WAKE, 4097, 2},
    {"pair", pair_chain, 64, LIMIT_PAIR, 1537, 1538},
    {"slli", slli_chain, 32, LIMIT_WAKE, 0, 2},
};

int main(void)
{
    int failures = 0;
    uart_puts("ALULAT begin\n");
    for (unsigned i = 0; i < sizeof(probes) / sizeof(probes[0]); i++) {
        const struct probe *p = &probes[i];
        struct result r;
        p->run(2, 0, &r); /* warm the instruction path */
        unsigned long cycles = p->run(GROUPS, 0x7200 + i, &r);
        /* Include the decrement and branch per group and three counter reads.
         * At most two instructions retire per cycle. */
        unsigned long body = GROUPS * (p->ops_per_group + 2);
        if (r.retired != body + 3 || cycles < body / 2 || r.t4 != p->t4 || r.t5 != p->t5) {
            uart_printf("ALULAT invalid %s cycles=%lu instret=%lu t4=%lx t5=%lx\n",
                        p->name,
                        cycles,
                        r.retired,
                        r.t4,
                        r.t5);
            failures++;
            continue;
        }
        unsigned long v = cycles * 100 / (GROUPS * p->ops_per_group);
        uart_printf("ALULAT %s cycles/op=%lu.%02lu\n", p->name, v / 100, v % 100);
#ifdef ALULAT_LIMITS
        if (v > p->limit) {
            uart_printf("ALULAT over limit: %s %lu.%02lu above %lu.%02lu\n",
                        p->name,
                        v / 100,
                        v % 100,
                        p->limit / 100,
                        p->limit % 100);
            failures++;
        }
#endif
    }
    if (failures) {
        uart_printf("<<FAIL>> %d failed ALU chains\n", failures);
        return 1;
    }
    uart_puts("ALULAT <<PASS>>\n");
    return 0;
}
