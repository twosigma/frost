/*
 * Copyright (c) 2026 John Goodacre.
 *
 * Fetch-alignment probe. With fixed 8-byte sequential steps, an odd-word
 * entry used to keep odd windows, one in four straddling
 * two lines and waiting for both. With realignment at the line boundary, every
 * entry streams at the even-entry rate after its entry line and realignment.
 * Each stream runs twice and reports the second run. fa_time issues fence.i
 * before each run, so the instruction cache is invalidated before measurement.
 * FETCH_ALIGN_LIMITS turns the cached-DDR comparison into a pass/fail check:
 * each entry within 1/16 + 48 cycles of the even entry.
 */
#include "uart.h"
#include <stdint.h>

struct result {
    unsigned long sum, cycles;
};
extern struct result fa_time(void (*entry)(void));
extern void fa_ddr_w0(void), fa_ddr_w1(void), fa_ddr_w7(void), fa_ddr_h28(void), fa_ddr_h30(void);
extern void fa_bram_w0(void), fa_bram_w1(void), fa_bram_w7(void), fa_bram_h28(void),
    fa_bram_h30(void);

#define EXPECT (512ul * (3 + 5 + 7))

static int failures;

static unsigned long run(const char *tier, const char *name, void (*entry)(void))
{
    struct result r = fa_time(entry);
    r = fa_time(entry);
    uart_printf("FA %s %s entry=%lx sum=%lu cycles=%lu\n",
                tier,
                name,
                (unsigned long) entry,
                r.sum,
                r.cycles);
    if (r.sum != EXPECT) {
        uart_printf("FA %s %s wrong sum %lu (want %lu)\n", tier, name, r.sum, EXPECT);
        failures++;
    }
    return r.cycles;
}

static void tier(const char *t, void (*const e[5])(void), int limits)
{
    static const char *const names[5] = {"w0", "w1", "w7", "h28", "h30"};
    unsigned long base = run(t, names[0], e[0]);
    for (int i = 1; i < 5; i++) {
        unsigned long c = run(t, names[i], e[i]);
        if (limits && c > base + base / 16 + 48) {
            uart_printf("FA %s %s %lu cycles against %lu at an even entry\n", t, names[i], c, base);
            failures++;
        }
    }
}

int main(void)
{
    static void (*const ddr[5])(void) = {fa_ddr_w0, fa_ddr_w1, fa_ddr_w7, fa_ddr_h28, fa_ddr_h30};
    static void (*const bram[5])(void) = {
        fa_bram_w0, fa_bram_w1, fa_bram_w7, fa_bram_h28, fa_bram_h30};
    int limits = 0;
#ifdef FETCH_ALIGN_LIMITS
    limits = 1;
#endif
    uart_puts("FA begin\n");
    tier("ddr", ddr, limits);
    tier("bram", bram, 0);
    if (failures) {
        uart_printf("<<FAIL>> %d fetch-alignment checks\n", failures);
        return 1;
    }
    uart_puts("FA <<PASS>>\n");
    return 0;
}
