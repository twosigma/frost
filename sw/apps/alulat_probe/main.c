/*
 * Copyright (c) 2026 John Goodacre.
 *
 * Dependent-ALU latency probe. Each chain is 16 groups of 32 dependent
 * operations; the result is cycles per operation in hundredths. INT_RS
 * issues an operation on a single-cycle ALU result back to back, so a chain
 * of adds, subtracts, logic operations, W forms or shifts takes about one
 * cycle per operation (1.01 to 1.09 measured). Two independent add chains
 * take 1.02 cycles per operation: port 1 issues no entry that is ready only
 * through a wakeup lane. ALULAT_LIMITS turns the printed counts into
 * pass/fail assertions.
 */
#include "uart.h"

extern unsigned long add_chain(unsigned long, unsigned long);
extern unsigned long addi_chain(unsigned long, unsigned long);
extern unsigned long xor_chain(unsigned long, unsigned long);
extern unsigned long addw_chain(unsigned long, unsigned long);
extern unsigned long sub_chain(unsigned long, unsigned long);
extern unsigned long mix_chain(unsigned long, unsigned long);
extern unsigned long pair_chain(unsigned long, unsigned long);
extern unsigned long slli_chain(unsigned long, unsigned long);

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
    unsigned long (*run)(unsigned long, unsigned long);
    unsigned long ops_per_group;
    unsigned long limit;
};

static const struct probe probes[] = {
    {"add", add_chain, 32, LIMIT_WAKE},
    {"addi", addi_chain, 32, LIMIT_WAKE},
    {"xor", xor_chain, 32, LIMIT_WAKE},
    {"addw", addw_chain, 32, LIMIT_WAKE},
    {"sub", sub_chain, 32, LIMIT_WAKE},
    {"mix", mix_chain, 192, LIMIT_WAKE},
    {"pair", pair_chain, 64, LIMIT_PAIR},
    {"slli", slli_chain, 32, LIMIT_WAKE},
};

int main(void)
{
    int failures = 0;
    uart_puts("ALULAT begin\n");
    for (unsigned i = 0; i < sizeof(probes) / sizeof(probes[0]); i++) {
        const struct probe *p = &probes[i];
        p->run(2, 0); /* warm the instruction path */
        unsigned long cycles = p->run(GROUPS, 0x7200 + i);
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
        uart_printf("<<FAIL>> %d chains over their limits\n", failures);
        return 1;
    }
    uart_puts("ALULAT <<PASS>>\n");
    return 0;
}
